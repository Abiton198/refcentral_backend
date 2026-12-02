
"""
RefCentral Player Photo Routes.

Responsibilities:
    1. Upload or replace a player's private profile photo.
    2. View a player's photo with team-manager authorization.
    3. Delete a player's photo.
    4. Compare a registered photo with a match-day selfie using local OpenCV.

Security:
    - Team managers can manage photos for their own team's players.
    - Match-day comparisons are restricted to the referee assigned to the
      specified appointment.
    - Photos remain in private Firebase Storage.
    - No permanent public Storage URL is returned.
    - A face similarity score is not definitive proof of identity.

Routes:
    POST   /api/teams/{team_id}/players/{player_id}/photo
    GET    /api/teams/{team_id}/players/{player_id}/photo
    DELETE /api/teams/{team_id}/players/{player_id}/photo

    POST   /api/teams/{team_id}/players/{player_id}/verify-face
           Requires appointment_id as a multipart form field and the
           match-day image as the "file" multipart field.
"""

from datetime import datetime, timezone
import io
import logging

import cv2
import numpy as np

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse

from app.services.firestore_service import get_firestore_client
from app.services.storage_service import (
    delete_file,
    get_bucket,
    upload_file,
)
from app.services.team_access_service import require_team_manager
from app.services.appointment_access_service import (
    get_appointment_document,
    require_referee,
)
from app.utils.auth import get_current_user


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/teams",
    tags=["Player Photos"],
)

MAX_IMAGE_BYTES = 5 * 1024 * 1024
ALLOWED_CONTENT_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def get_db():
    """Return the configured Firestore client."""
    return get_firestore_client()


def get_authenticated_uid(current_user: dict) -> str:
    """Get the authenticated Firebase UID from the current-user dependency."""
    uid = current_user.get("uid")

    if not uid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authenticated user ID is missing.",
        )

    return str(uid)


def get_player_for_team(team_id: str, player_id: str):
    """
    Load a player and ensure the player's teamId matches the requested team.
    Returns the Firestore document reference and player dictionary.
    """
    db = get_db()
    player_ref = db.collection("players").document(player_id)
    snapshot = player_ref.get()

    if not snapshot.exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Player not found.",
        )

    player = snapshot.to_dict() or {}

    if player.get("teamId") != team_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This player does not belong to this team.",
        )

    return player_ref, player


async def read_valid_image(file: UploadFile) -> tuple[bytes, str]:
    """
    Read an uploaded image with a size limit and verify that OpenCV can
    decode its contents. Do not rely on the browser-supplied MIME type alone.
    """
    content_type = (file.content_type or "").lower().split(";")[0].strip()

    if content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Only JPEG, PNG and WebP images are supported.",
        )

    contents = await file.read(MAX_IMAGE_BYTES + 1)

    if not contents:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The uploaded photo is empty.",
        )

    if len(contents) > MAX_IMAGE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="The photo must not exceed 5 MB.",
        )

    encoded = np.frombuffer(contents, dtype=np.uint8)
    decoded = cv2.imdecode(encoded, cv2.IMREAD_COLOR)

    if decoded is None:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="The uploaded file is not a valid supported image.",
        )

    height, width = decoded.shape[:2]

    if width < 100 or height < 100:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The image is too small. Upload a clearer photo.",
        )

    return contents, content_type


def write_audit_event(
    player_id: str,
    actor_uid: str,
    action: str,
    details: dict | None = None,
):
    """Record a minimal audit event under the player document."""
    get_db().collection("players").document(player_id).collection(
        "auditTrail"
    ).add(
        {
            "action": action,
            "actorUid": actor_uid,
            "details": details or {},
            "createdAt": datetime.now(timezone.utc),
        }
    )


def ensure_active_player(player: dict):
    """Prevent inactive players from being used in match-day checks."""
    if str(player.get("status", "active")).lower() != "active":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This player is not active.",
        )


# ---------------------------------------------------------------------------
# Upload or replace a player's private profile photo
# ---------------------------------------------------------------------------

@router.post("/{team_id}/players/{player_id}/photo")
async def upload_player_photo(
    team_id: str,
    player_id: str,
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    """Allow a team manager to upload or replace their player's photo."""
    uid = get_authenticated_uid(current_user)

    require_team_manager(uid, team_id)

    player_ref, player = get_player_for_team(team_id, player_id)
    ensure_active_player(player)

    contents, content_type = await read_valid_image(file)

    # A fixed private Storage path makes replacing the current photo simple.
    storage_path = f"players/{player_id}/profile/photo"

    try:
        upload_file(
            io.BytesIO(contents),
            storage_path,
            content_type,
        )
    except Exception as exc:
        logger.exception("Player photo upload failed.")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The photo could not be saved. Please try again.",
        ) from exc

    photo_api_url = (
        f"/api/teams/{team_id}/players/{player_id}/photo"
    )

    try:
        player_ref.update(
            {
                "photoStoragePath": storage_path,
                "photoUrl": photo_api_url,
                "updatedBy": uid,
                "updatedAt": datetime.now(timezone.utc),
            }
        )
    except Exception as exc:
        # Avoid returning a success response when the database update failed.
        # The uploaded file may need cleanup or a retry.
        logger.exception("Could not update player photo metadata.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The photo was uploaded, but its player record could "
                   "not be updated. Contact an administrator.",
        ) from exc

    write_audit_event(
        player_id,
        uid,
        "profile_photo_uploaded",
        {"teamId": team_id},
    )

    return {
        "success": True,
        "message": "Player photo uploaded successfully.",
        "player_id": player_id,
        "photo_url": photo_api_url,
    }


# ---------------------------------------------------------------------------
# View a player's private photo
# ---------------------------------------------------------------------------

@router.get("/{team_id}/players/{player_id}/photo")
def get_player_photo(
    team_id: str,
    player_id: str,
    current_user: dict = Depends(get_current_user),
):
    """
    Return a private photo to a team manager who manages the player's team.
    Referee access to photos is handled separately by the verification route.
    """
    uid = get_authenticated_uid(current_user)
    require_team_manager(uid, team_id)

    _, player = get_player_for_team(team_id, player_id)
    storage_path = player.get("photoStoragePath")

    if not storage_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Player does not have a photo.",
        )

    try:
        blob = get_bucket().blob(storage_path)

        if not blob.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Player photo file not found.",
            )

        photo_bytes = blob.download_as_bytes()
        content_type = blob.content_type or "image/jpeg"

    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Could not retrieve player photo.")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The photo is temporarily unavailable.",
        ) from exc

    return StreamingResponse(
        iter([photo_bytes]),
        media_type=content_type,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ---------------------------------------------------------------------------
# Delete a player's private photo
# ---------------------------------------------------------------------------

@router.delete("/{team_id}/players/{player_id}/photo")
def delete_player_photo(
    team_id: str,
    player_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Allow a team manager to remove their player's profile photo."""
    uid = get_authenticated_uid(current_user)
    require_team_manager(uid, team_id)

    player_ref, player = get_player_for_team(team_id, player_id)
    storage_path = player.get("photoStoragePath")

    if storage_path:
        try:
            delete_file(storage_path)
        except Exception as exc:
            logger.exception("Could not delete player photo from Storage.")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The photo could not be deleted from storage.",
            ) from exc

    player_ref.update(
        {
            "photoStoragePath": None,
            "photoUrl": None,
            "updatedBy": uid,
            "updatedAt": datetime.now(timezone.utc),
        }
    )

    write_audit_event(
        player_id,
        uid,
        "profile_photo_deleted",
        {"teamId": team_id},
    )

    return {
        "success": True,
        "message": "Player photo removed.",
        "player_id": player_id,
    }


# ---------------------------------------------------------------------------
# Match-day face comparison using local OpenCV
# ---------------------------------------------------------------------------

@router.post("/{team_id}/players/{player_id}/verify-face")
async def verify_player_face(
    team_id: str,
    player_id: str,
    appointment_id: str = Form(...),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    """
    Compare a registered player photo with a match-day selfie.

    Only the referee assigned to this appointment can perform the comparison.
    The player must belong to one of the fixture's teams.

    The returned similarity is advisory. It does not automatically confirm
    identity or replace inspection of the player's ID document.
    """
    uid = get_authenticated_uid(current_user)

    # Confirm referee role, including the existing legacy referees fallback.
    require_referee(uid)

    # The service accepts an appointment ID and returns its document or None.
    appointment = get_appointment_document(appointment_id)

    if not appointment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Appointment not found.",
        )

    # Require this user to be the referee explicitly assigned to this fixture.
    if appointment.get("refereeId") != uid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the referee assigned to this appointment can "
                   "verify players.",
        )

    # Team IDs are required so that the player can be tied to this fixture.
    fixture_team_ids = {
        appointment.get("homeTeamId"),
        appointment.get("awayTeamId"),
    }
    fixture_team_ids.discard(None)
    fixture_team_ids.discard("")

    if team_id not in fixture_team_ids:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This team is not part of the specified appointment.",
        )

    player_ref, player = get_player_for_team(team_id, player_id)
    ensure_active_player(player)

    reference_path = player.get("photoStoragePath")

    if not reference_path:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The player does not have a registered profile photo.",
        )

    # Validate the match-day image before downloading or processing the
    # registered image. No uploaded image is written to public storage.
    live_image, _ = await read_valid_image(file)

    try:
        reference_blob = get_bucket().blob(reference_path)

        if not reference_blob.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="The registered player photo could not be found.",
            )

        reference_image = reference_blob.download_as_bytes()

    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Could not load registered player photo.")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The registered photo is temporarily unavailable.",
        ) from exc

    # Import lazily so that the rest of the API can start even if the
    # local model files have not yet been installed.
    try:
        from app.services.face_match_service import (
            compare_face_images,
            FaceMatchError,
        )

        comparison = compare_face_images(
            reference_image,
            live_image,
        )

    except FaceMatchError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    except RuntimeError as exc:
        logger.exception("OpenCV face models are not configured.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Face comparison is not configured. Install the "
                   "required local face models.",
        ) from exc

    except Exception as exc:
        logger.exception("Unexpected face-comparison failure.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Face comparison is temporarily unavailable.",
        ) from exc

    # Store the minimum useful audit information. Do not store the live
    # selfie or face embedding in this audit record.
    audit_data = {
        "appointmentId": appointment_id,
        "teamId": team_id,
        "result": comparison["result"],
        "score": comparison["score"],
        "engine": comparison["engine"],
        "automatedIdentityConfirmed": False,
    }

    try:
        write_audit_event(
            player_id,
            uid,
            "matchday_face_comparison",
            audit_data,
        )
    except Exception as exc:
        logger.exception("Could not record face-comparison audit event.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The comparison was made, but the audit record could "
                   "not be saved. Please contact an administrator.",
        ) from exc

    return {
        "success": True,
        "appointment_id": appointment_id,
        "team_id": team_id,
        "player_id": player_id,
        "comparison": comparison,
        "review_required": True,
    }
