# app/services/settings_service.py
from datetime import datetime
from app.core.config import settings
from app.core.logger import get_logger
from app.core.database import get_db  # FaceTrack stage 3: works on SQLite and PostgreSQL

logger = get_logger(__name__)


def get_setting(key: str, fallback: float) -> float:
    """
    Read a setting value from SQLite app_settings table.
    Returns fallback (from config.py) if key is not set in DB.

    Priority chain this function implements:
        DB value (set by admin UI)  >  fallback (config.py default)
    """
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
        if row:
            return float(row["value"])
    except Exception as e:
        logger.warning(f"[Settings] Could not read '{key}' from DB: {e}")
    return fallback


def update_setting(key: str, value: float) -> bool:
    """
    Write or overwrite a threshold setting from the admin UI.
    Uses INSERT OR REPLACE so calling this on an existing key updates it.
    """
    try:
        with get_db() as conn:
            conn.execute("""
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE
                SET value      = excluded.value,
                    updated_at = excluded.updated_at
            """, (key, str(value), datetime.now().isoformat()))
            conn.commit()
        logger.info(f"[Settings] '{key}' updated to {value}")
        return True
    except Exception as e:
        logger.error(f"[Settings] Failed to update '{key}': {e}")
        return False


def get_all_settings() -> dict:
    """
    Return all effective threshold and configuration values for the admin UI settings page.
    Each value reflects: DB override if set, else config.py default.
    """
    return {
        "similarity_threshold": get_setting(
            "similarity_threshold",
            fallback=settings.similarity_threshold,
        ),
        "anti_spoofing_threshold": get_setting(
            "anti_spoofing_threshold",
            fallback=settings.anti_spoofing_threshold,
        ),
        "auto_capture_threshold": get_setting(
            "auto_capture_threshold",
            fallback=settings.auto_capture_threshold,
        ),
        "auto_capture_images_per_session": get_setting(
            "auto_capture_images_per_session",
            fallback=settings.auto_capture_images_per_session,
        ),
        "auto_capture_cooldown": get_setting(
            "auto_capture_cooldown",
            fallback=settings.auto_capture_cooldown,
        ),
        "cleanup_retention_days": get_setting(
            "cleanup_retention_days",
            fallback=settings.cleanup_retention_days,
        ),
        **get_many(FACETRACK_KEYS),  # FaceTrack kiosk and anti-spoofing settings
    }


# ── FaceTrack additions ──────────────────────────────────────────────────────
# Adjustable kiosk and anti-spoofing settings. Defaults live in config.py.
# Each rule is (min, max, description); "flag" settings accept only 0 or 1.

def _rule(key: str) -> tuple[float, float, str]:
    if key == "kiosk_min_face_px":
        return 0, 480, "Smallest face accepted at the kiosk: shortest side in pixels at 640x480."
    if key == "liveness_window_frames":
        return 1, 10, "Frames per kiosk scan; all must be live (the lowest score is used)."
    if key == "liveness_borderline_margin":
        return 0, 0.5, "Scores less than this above the liveness threshold count as not live (borderline)."
    if key == "liveness_frame_interval_ms":
        return 0, 500, "Time between the frames of one kiosk scan, in milliseconds."
    if key == "kiosk_lockout_failures":
        return 1, 20, "Failed scans in a row at one entrance before that kiosk is locked."
    if key == "kiosk_lockout_seconds":
        return 0, 600, "How long a kiosk stays locked after repeated failed scans (0 = never lock)."
    if key == "late_after_minutes":
        return 0, 1439, "A clock-in later than this many minutes after midnight counts as late (540 = 09:00)."
    if key.endswith("_enabled"):
        return 0, 1, "1 = rule on, 0 = rule off."
    if key == "spoof_crop_scale":
        return 1, 4, "Liveness model crop: side = largest face box side times this."
    if key.endswith(("_penalty", "_factor")) or key.startswith(("spoof_attack_", "spoof_skin_low", "spoof_skin_mid")) \
            or "density" in key or key.startswith("spoof_glare_high") or key.startswith("spoof_glare_low") \
            or key == "spoof_moire_center_fraction":
        return 0, 1, "Value between 0 and 1."
    if key == "spoof_low_sharpness":
        return 0, 10000, "Laplacian variance below which a crop counts as blurry."
    if key.startswith("spoof_canny_"):
        return 0, 1000, "Edge detector threshold."
    if key.startswith("spoof_moire_"):
        return 0, 100, "Frequency peak-to-average ratio."
    return 0, 255, "OpenCV HSV value (hue 0 to 179, saturation and value 0 to 255)."


FACETRACK_KEYS = ["kiosk_min_face_px", "late_after_minutes",
                  "liveness_window_frames", "liveness_frame_interval_ms", "liveness_borderline_margin",
                  "kiosk_lockout_failures", "kiosk_lockout_seconds"] + [k for k in type(settings).model_fields if k.startswith("spoof_")]
FACETRACK_RULES = {k: _rule(k) for k in FACETRACK_KEYS}
FLAG_KEYS = {k for k in FACETRACK_KEYS if k.endswith("_enabled")}


def validate_facetrack_value(key: str, value: float) -> float:
    lo, hi, _ = FACETRACK_RULES[key]
    if key in FLAG_KEYS and value not in (0, 1):
        raise ValueError(f"{key} must be 0 (off) or 1 (on)")
    if key in ("liveness_window_frames", "kiosk_lockout_failures") and value != int(value):
        raise ValueError(f"{key} must be a whole number")
    if not (lo <= value <= hi):
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return float(value)


def get_many(keys: list[str]) -> dict:
    """Read several settings in one query (DB override, else config.py default)."""
    values = {k: float(getattr(settings, k)) for k in keys}
    try:

        marks = ", ".join("?" * len(keys))
        with get_db() as conn:
            for row in conn.execute(f"SELECT key, value FROM app_settings WHERE key IN ({marks})", keys):
                values[row["key"]] = float(row["value"])
    except Exception as e:
        logger.warning(f"[Settings] Could not read settings from DB, using defaults: {e}")
    return values


def reset_setting(key: str) -> bool:
    """
    Reset a setting by deleting its override from SQLite app_settings table.
    """
    try:
        with get_db() as conn:
            conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))
            conn.commit()
        return True
    except Exception as e:
        logger.error(f"[Settings] Failed to reset '{key}': {e}")
        return False