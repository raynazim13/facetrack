# app/controller/settings.py
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from app.services.settings_service import get_all_settings, update_setting, reset_setting
from app.services.settings_service import FACETRACK_KEYS, FACETRACK_RULES, validate_facetrack_value
from app.core.config import settings
from app.core.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/settings", tags=["Settings"])

# ── Valid config keys — only these are accepted ─────────────────────────
ALLOWED_KEYS = {
    "similarity_threshold",
    "anti_spoofing_threshold",
    "auto_capture_threshold",
    "auto_capture_images_per_session",
    "auto_capture_cooldown",
    "cleanup_retention_days",
    *FACETRACK_KEYS,  # FaceTrack: kiosk minimum face size and anti-spoofing heuristic
}

# ── Request body schema ────────────────────────────────────────────────────
class SettingUpdate(BaseModel):
    value: float

# ══════════════════════════════════════════════════════════════════════════════
# GET /api/settings/
# Returns all current effective config values
# ══════════════════════════════════════════════════════════════════════════════
@router.get("/")
def get_settings():
    """
    Return all current effective config values.
    Each value reflects: DB override if set → else config.py default.
    """
    current = get_all_settings()
    return {
        "settings": current,
        "defaults": {
            "similarity_threshold":             settings.similarity_threshold,
            "anti_spoofing_threshold":          settings.anti_spoofing_threshold,
            "auto_capture_threshold":           settings.auto_capture_threshold,
            "auto_capture_images_per_session":  settings.auto_capture_images_per_session,
            "auto_capture_cooldown":            settings.auto_capture_cooldown,
            "cleanup_retention_days":           settings.cleanup_retention_days,
            **{k: getattr(settings, k) for k in FACETRACK_KEYS},
        },
        "descriptions": {
            **{k: FACETRACK_RULES[k][2] for k in FACETRACK_KEYS},
            "similarity_threshold":
                "Minimum cosine similarity score to accept an identity match (0.0–1.0). "
                "Higher = stricter matching, fewer false accepts.",
            "anti_spoofing_threshold":
                "Minimum MiniFASNetV2 confidence to classify a face as REAL (0.0–1.0). "
                "Higher = stricter liveness, fewer spoof accepts.",
            "auto_capture_threshold":
                "Minimum recognition score to auto-capture a frame for Day 2 re-enrollment (0.0–1.0). "
                "Should be >= similarity_threshold.",
            "auto_capture_images_per_session":
                "Number of silent auto-captures collected before updating the face embedding.",
            "auto_capture_cooldown":
                "Minimum cooldown time (seconds) between silent auto-captures.",
            "cleanup_retention_days":
                "Number of days to retain auto-captured face images on disk before deletion.",
        }
    }

# ══════════════════════════════════════════════════════════════════════════════
# PUT /api/settings/{key}
# Update a single config value
# ══════════════════════════════════════════════════════════════════════════════
@router.put("/{key}")
def update_threshold(key: str, body: SettingUpdate):
    """
    Update a single configuration setting.
    Value is written to SQLite app_settings table.
    Takes effect immediately — no restart required.
    """
    if key not in ALLOWED_KEYS:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown setting '{key}'. Allowed: {sorted(ALLOWED_KEYS)}"
        )

    val = body.value

    # FaceTrack keys: generic range check from settings_service.FACETRACK_RULES
    if key in FACETRACK_RULES:
        try:
            val = validate_facetrack_value(key, val)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))

    # Validate data types and ranges based on setting key
    if key in ["similarity_threshold", "anti_spoofing_threshold", "auto_capture_threshold"]:
        if not (0.0 <= val <= 1.0):
            raise HTTPException(status_code=422, detail=f"{key} must be between 0.0 and 1.0")
        val = round(val, 4)
    elif key in ["auto_capture_images_per_session", "cleanup_retention_days"]:
        if val < 1.0 or not val.is_integer():
            raise HTTPException(status_code=422, detail=f"{key} must be a positive integer >= 1")
        val = int(val)
    elif key == "auto_capture_cooldown":
        if val < 0.0:
            raise HTTPException(status_code=422, detail=f"{key} must be >= 0.0")

    # Business rule validation
    if key == "auto_capture_threshold":
        current_similarity = get_all_settings()["similarity_threshold"]
        if val < current_similarity:
            raise HTTPException(
                status_code=422,
                detail=f"auto_capture_threshold ({val}) must be >= similarity_threshold ({current_similarity})."
            )
    elif key == "similarity_threshold":
        current_autocapture = get_all_settings()["auto_capture_threshold"]
        if val > current_autocapture:
            raise HTTPException(
                status_code=422,
                detail=f"similarity_threshold ({val}) must be <= auto_capture_threshold ({current_autocapture})."
            )

    success = update_setting(key, val)
    if not success:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to update '{key}' — check logs"
        )

    logger.info(f"[API/Settings] '{key}' updated to {val}")
    return {
        "message": f"'{key}' updated successfully",
        "key":     key,
        "value":   val,
    }

# ══════════════════════════════════════════════════════════════════════════════
# DELETE /api/settings/{key}
# Reset a single config value back to default
# ══════════════════════════════════════════════════════════════════════════════
@router.delete("/{key}")
def reset_threshold(key: str):
    """
    Reset a configuration setting to its default by removing the DB override.
    """
    if key not in ALLOWED_KEYS:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown setting '{key}'. Allowed: {sorted(ALLOWED_KEYS)}"
        )

    success = reset_setting(key)
    if not success:
        raise HTTPException(status_code=500, detail=f"Failed to reset '{key}'")

    defaults = {
        "similarity_threshold":             settings.similarity_threshold,
        "anti_spoofing_threshold":          settings.anti_spoofing_threshold,
        "auto_capture_threshold":           settings.auto_capture_threshold,
        "auto_capture_images_per_session":  settings.auto_capture_images_per_session,
        "auto_capture_cooldown":            settings.auto_capture_cooldown,
        "cleanup_retention_days":           settings.cleanup_retention_days,
        **{k: getattr(settings, k) for k in FACETRACK_KEYS},
    }

    logger.info(f"[API/Settings] '{key}' reset to default ({defaults[key]})")
    return {
        "message":         f"'{key}' reset to default",
        "key":             key,
        "restored_default": defaults[key],
    }