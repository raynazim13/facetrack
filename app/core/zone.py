# app/core/zone.py
# FaceTrack hybrid split: which zone this process runs as (docs/HYBRID_DESIGN.md).
#   all    - the original single-process app (default)
#   office - kiosk, face engine, embeddings, live attendance, enrolment, door simulation
#   cloud  - admin portal, auth, long-term attendance, dashboard, export, audit
from app.core.config import settings


def role() -> str:
    return settings.facetrack_role


def is_office() -> bool:
    return settings.facetrack_role == "office"


def is_cloud() -> bool:
    return settings.facetrack_role == "cloud"


def has_face_data() -> bool:
    """Only the office zone (or the single-process app) may hold face templates."""
    return settings.facetrack_role in ("all", "office")
