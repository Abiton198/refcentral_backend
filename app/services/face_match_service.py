
"""
RefCentral local face-matching service.

Purpose:
    Compare a player's enrolled registration photo with a match-day selfie.

Technology:
    OpenCV YuNet face detector + OpenCV SFace face recognizer.
    All image processing runs locally in the backend.

Important:
    Similarity scores are not proof of identity. The thresholds below are
    starting points for testing, not validated production thresholds.
    Match-day results must support referee review rather than replace it.
"""

from pathlib import Path
from typing import Any

import cv2
import numpy as np


# Resolve model paths from the backend project root.
# If this file is app/services/face_match_service.py, parents[2] is the
# backend project root.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
MODEL_DIR = PROJECT_ROOT / "models"

DETECTOR_MODEL = MODEL_DIR / "face_detection_yunet_2026may.onnx"
RECOGNIZER_MODEL = MODEL_DIR / "face_recognition_sface_2021dec.onnx"

MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB per image

# These are provisional demo thresholds. Validate them using consented
# test images before relying on any classification.
DEMO_MATCH_THRESHOLD = 0.45
DEMO_REVIEW_THRESHOLD = 0.30


class FaceMatchError(Exception):
    """Raised when an image cannot be processed safely."""


def _load_models():
    """Load the local OpenCV models and fail clearly if they are missing."""
    if not DETECTOR_MODEL.is_file():
        raise RuntimeError(
            f"YuNet model not found: {DETECTOR_MODEL}"
        )

    if not RECOGNIZER_MODEL.is_file():
        raise RuntimeError(
            f"SFace model not found: {RECOGNIZER_MODEL}"
        )

    try:
        detector = cv2.FaceDetectorYN_create(
            str(DETECTOR_MODEL),
            "",
            (320, 320),
            0.8,
            0.3,
            5000,
        )

        recognizer = cv2.FaceRecognizerSF_create(
            str(RECOGNIZER_MODEL),
            "",
        )
    except cv2.error as exc:
        raise RuntimeError(
            "Could not load the OpenCV face models. "
            "Check the model files and OpenCV installation."
        ) from exc

    return detector, recognizer


# Load once when the module is imported, not once per request.
_FACE_DETECTOR, _FACE_RECOGNIZER = _load_models()


def _decode_image(image_bytes: bytes) -> np.ndarray:
    """Decode and validate uploaded image bytes."""
    if not image_bytes:
        raise FaceMatchError("The uploaded photo is empty.")

    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise FaceMatchError("The photo exceeds the 5 MB limit.")

    encoded = np.frombuffer(image_bytes, dtype=np.uint8)
    image = cv2.imdecode(encoded, cv2.IMREAD_COLOR)

    if image is None:
        raise FaceMatchError(
            "The photo could not be opened. Upload a valid JPEG or PNG."
        )

    height, width = image.shape[:2]

    if width < 100 or height < 100:
        raise FaceMatchError(
            "The photo is too small. Please upload a clearer image."
        )

    return image


def _get_single_face(image: np.ndarray) -> np.ndarray:
    """Detect exactly one face and return its YuNet detection row."""
    height, width = image.shape[:2]

    _FACE_DETECTOR.setInputSize((width, height))

    try:
        _, faces = _FACE_DETECTOR.detect(image)
    except cv2.error as exc:
        raise FaceMatchError(
            "Face detection failed. Please try another photo."
        ) from exc

    if faces is None or len(faces) == 0:
        raise FaceMatchError(
            "No face detected. Face the camera in good lighting."
        )

    if len(faces) != 1:
        raise FaceMatchError(
            "More than one face was detected. Only the player "
            "should appear in the photo."
        )

    face = faces[0]

    # YuNet provides the face rectangle in the first four values.
    face_width = float(face[2])
    face_height = float(face[3])

    if face_width < 40 or face_height < 40:
        raise FaceMatchError(
            "The face is too small. Move closer to the camera."
        )

    return face


def _get_face_embedding(image_bytes: bytes) -> np.ndarray:
    """Create an SFace feature vector from a single face."""
    image = _decode_image(image_bytes)
    face = _get_single_face(image)

    try:
        aligned_face = _FACE_RECOGNIZER.alignCrop(image, face)
        features = _FACE_RECOGNIZER.feature(aligned_face)
    except cv2.error as exc:
        raise FaceMatchError(
            "The face could not be processed. Please retake the photo."
        ) from exc

    if features is None or not np.isfinite(features).all():
        raise FaceMatchError(
            "A usable face representation could not be created."
        )

    return features


def compare_face_images(
    reference_image: bytes,
    live_image: bytes,
) -> dict[str, Any]:
    """
    Compare a registered photo with a match-day photo.

    Returns a cosine similarity score and a provisional review result.
    Scores are model similarities, not percentages or identity probabilities.
    """
    reference_features = _get_face_embedding(reference_image)
    live_features = _get_face_embedding(live_image)

    try:
        score = float(
            _FACE_RECOGNIZER.match(
                reference_features,
                live_features,
                cv2.FaceRecognizerSF_FR_COSINE,
            )
        )
    except cv2.error as exc:
        raise FaceMatchError(
            "The face comparison failed. Please try again."
        ) from exc

    if not np.isfinite(score):
        raise FaceMatchError("The face comparison returned an invalid score.")

    # Never describe this result as definitive identity verification.
    if score >= DEMO_MATCH_THRESHOLD:
        result = "possible_match"
        message = (
            "The photos appear similar. Continue with the referee's "
            "identity checks."
        )
    elif score >= DEMO_REVIEW_THRESHOLD:
        result = "manual_review"
        message = (
            "The result is inconclusive. The referee must review the "
            "player's photo and identification."
        )
    else:
        result = "low_similarity"
        message = (
            "The photos have low similarity. Check photo quality and "
            "verify the player's identity manually."
        )

    return {
        "engine": "opencv_sface",
        "score": round(score, 4),
        "result": result,
        "message": message,
        "automated_identity_confirmed": False,
    }
