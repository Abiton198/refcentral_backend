
"""
RefCentral Teamsheet Routes

Team managers submit a squad for their own team and fixture.
Appointed referees and executives can retrieve teamsheets for
fixtures they are authorized to view.

Firestore:
    teamsheets/{appointment_id}_{team_id}
"""

from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.services.firestore_service import get_firestore_client
from app.services.team_access_service import require_team_manager
from app.services.appointment_access_service import (
    get_appointment_document,
    require_appointment_view_access,
    require_executive,
)
from app.utils.auth import get_current_user


router = APIRouter(prefix="/api/appointments", tags=["Teamsheets"])


class TeamsheetSubmission(BaseModel):
    """Player IDs selected from the team's registered roster."""

    team_id: str = Field(min_length=1)
    player_ids: list[str] = Field(min_length=1, max_length=40)
    status: Literal["draft", "submitted"] = "submitted"


def get_db():
    """Return the configured Firestore client."""
    return get_firestore_client()


def get_uid(current_user: dict) -> str:
    """Require a Firebase-authenticated user ID."""
    uid = current_user.get("uid")
    if not uid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authenticated user ID is missing",
        )
    return uid


def load_appointment(appointment_id: str) -> dict:
    """Load an existing fixture or return 404."""
    appointment = get_appointment_document(appointment_id)
    if not appointment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Appointment not found",
        )
    return appointment


@router.put("/{appointment_id}/teamsheets")
def save_teamsheet(
    appointment_id: str,
    payload: TeamsheetSubmission,
    current_user: dict = Depends(get_current_user),
):
    """
    Save a draft or submit a team's matchday squad.

    Only an authorized manager of the selected team may write its sheet.
    Every player ID is checked against that team's registered roster.
    """
    uid = get_uid(current_user)
    appointment = load_appointment(appointment_id)
    team_id = payload.team_id

    if team_id not in (
        appointment.get("homeTeamId"),
        appointment.get("awayTeamId"),
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This team is not part of the selected fixture",
        )

    # Reuse the existing team-manager authorization service.
    require_team_manager(uid, team_id)

    # Avoid duplicate player entries.
    player_ids = list(dict.fromkeys(payload.player_ids))

    if len(player_ids) != len(payload.player_ids):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The selection contains duplicate players",
        )

    db = get_db()
    selected_players = []

    # Confirm each player exists, belongs to this team, and is active.
    for player_id in player_ids:
        snapshot = db.collection("players").document(player_id).get()

        if not snapshot.exists:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Selected player {player_id} was not found",
            )

        player = snapshot.to_dict() or {}

        if player.get("teamId") != team_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Player {player_id} does not belong to this team",
            )

        if player.get("status", "active") != "active":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Player {player_id} is not active",
            )

        selected_players.append({
            "playerId": player_id,
            "firstName": player.get("firstName", ""),
            "middleName": player.get("middleName", ""),
            "lastName": player.get("lastName", ""),
            "jerseyNumber": player.get("jerseyNumber"),
            "position": player.get("position"),
        })

    sheet_id = f"{appointment_id}_{team_id}"
    sheet_ref = db.collection("teamsheets").document(sheet_id)
    existing_snapshot = sheet_ref.get()
    existing = existing_snapshot.to_dict() or {}

    # Do not allow a manager to overwrite an already-submitted sheet
    # as a draft. Resubmission remains possible for corrections.
    now = datetime.now(timezone.utc)
    submitted = payload.status == "submitted"

    data = {
        "appointmentId": appointment_id,
        "fixtureId": appointment_id,
        "teamId": team_id,
        "teamName": (
            appointment.get("homeTeam", "")
            if team_id == appointment.get("homeTeamId")
            else appointment.get("awayTeam", "")
        ),
        "players": selected_players,
        "playerIds": [player["playerId"] for player in selected_players],
        "playerCount": len(selected_players),
        "status": payload.status,
        "updatedByUid": uid,
        "updatedAt": now,
    }

    if submitted:
        data["submittedByUid"] = uid
        data["submittedAt"] = now
    elif existing.get("status") == "submitted":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This teamsheet has already been submitted",
        )

    sheet_ref.set(data, merge=True)

    return {
        "success": True,
        "teamsheetId": sheet_id,
        "appointmentId": appointment_id,
        "teamId": team_id,
        "status": payload.status,
        "playerCount": len(selected_players),
        "message": (
            "Teamsheet submitted successfully"
            if submitted
            else "Teamsheet draft saved"
        ),
    }


@router.get("/{appointment_id}/teamsheets")
def list_teamsheets(
    appointment_id: str,
    current_user: dict = Depends(get_current_user),
):
    """
    Return teamsheets only to users authorized to view the fixture.
    The appointment access service enforces the existing role policy.
    """
    uid = get_uid(current_user)
    appointment = load_appointment(appointment_id)

    require_appointment_view_access(uid, appointment)

    db = get_db()
    snapshots = (
        db.collection("teamsheets")
        .where("appointmentId", "==", appointment_id)
        .stream()
    )

    user_role = str(
        current_user.get("role")
        or current_user.get("userRole")
        or ""
    ).lower()

    # Resolve role from the user record if the token has no role.
    if not user_role:
        user_doc = db.collection("users").document(uid).get()
        user_data = user_doc.to_dict() if user_doc.exists else {}
        user_role = str(
            user_data.get("role") or user_data.get("userRole") or ""
        ).lower()

    is_executive = user_role == "executive"
    is_referee = user_role == "referee" and (
        appointment.get("refereeId") == uid
    )

    results = []

    for snapshot in snapshots:
        sheet = snapshot.to_dict() or {}

        # Managers may only see their own team's sheet.
        if not is_executive and not is_referee:
            try:
                require_team_manager(uid, sheet.get("teamId", ""))
            except HTTPException:
                continue

        results.append({
            "teamsheetId": snapshot.id,
            **sheet,
        })

    return {
        "success": True,
        "appointmentId": appointment_id,
        "teamsheets": results,
    }
