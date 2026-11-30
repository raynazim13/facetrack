# app/services/kiosk_service.py
# FaceTrack kiosk scan (brief section 5, FR1 to FR8).
# The uploaded camera frame is decoded in memory, used for matching and then
# dropped. It is never written to disk or the database (NFR3, NFR4).
import math
import threading
import time
from datetime import timedelta

import cv2
import numpy as np

from app.core import timeutil
from app.core.logger import get_logger
from app.services import attendance_service, audit_service
from app.services.attendance_service import AttendanceError, resolve_entrance

logger = get_logger(__name__)

MAX_FRAME_BYTES = 5 * 1024 * 1024
MAX_FRAMES = 10   # upper bound of the liveness_window_frames setting

NOT_IDENTIFIED_TIPS = [
    "Face the camera directly.",
    "Remove anything covering your face, such as a mask or sunglasses.",
    "Check the lighting: avoid strong light behind you.",
]
MOVE_CLOSER = "Please move closer to the camera."
HOLD_STILL = "Please hold still and keep looking at the camera."
MESSAGES = {
    "no_face": "No face found. Please look at the camera and keep your face inside the frame.",
    "spoof_detected": "Live face not detected",
    "borderline": "We couldn't confirm a live face. Try again or use the front desk.",
    "not_identified": "We couldn't identify you",
    "checked_in": "Attendance recorded successfully",
    "already_checked_in": "You're already checked in",
    "already_checked_out": "You have already checked out today",
    "checked_out": "Check-out recorded successfully",
    "locked": "Too many unsuccessful scans. Please wait, or go to the front desk.",
}

# Lockout (per entrance, in server memory): failed scans in a row and the lock end time.
# A successful scan resets the count; "no face" results do not count.
FAILED_STATES = ("spoof_detected", "not_identified")
OK_STATES = ("checked_in", "already_checked_in", "already_checked_out")
_lock = threading.Lock()
_fails: dict[str, int] = {}
_locked_until: dict[str, object] = {}


def _lockout_settings() -> tuple[int, float]:
    from app.services.settings_service import get_many
    v = get_many(["kiosk_lockout_failures", "kiosk_lockout_seconds"])
    return int(v["kiosk_lockout_failures"]), v["kiosk_lockout_seconds"]


def _seconds_locked(entrance_name: str) -> int:
    until = _locked_until.get(entrance_name)
    if until is None:
        return 0
    left = (until - timeutil.now()).total_seconds()
    return math.ceil(left) if left > 0 else 0


def _count_result(entrance_name: str, state: str) -> int:
    """Update the failure count. Returns the lock length in seconds if this result
    locked the kiosk, else 0."""
    if state in OK_STATES:
        with _lock:
            _fails[entrance_name] = 0
        return 0
    if state not in FAILED_STATES:
        return 0
    limit, seconds = _lockout_settings()
    with _lock:
        _fails[entrance_name] = _fails.get(entrance_name, 0) + 1
        if _fails[entrance_name] < limit or seconds <= 0:
            return 0
        _fails[entrance_name] = 0   # a fresh count after the lock ends
        _locked_until[entrance_name] = timeutil.now() + timedelta(seconds=seconds)
    audit_service.log_action("kiosk_lockout", target=entrance_name,
                             reason=f"{limit} failed scans in a row; kiosk locked for {seconds:g} s")
    logger.info(f"[Kiosk] Locked for {seconds:g} s after {limit} failed scans · {entrance_name}")
    return math.ceil(seconds)


class KioskError(Exception):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.message, self.status = message, status


def window_settings() -> dict:
    """Frames per scan and the gap between them (the kiosk page reads these)."""
    from app.services.settings_service import get_many
    v = get_many(["liveness_window_frames", "liveness_frame_interval_ms"])
    return {"frames": int(v["liveness_window_frames"]), "interval_ms": int(v["liveness_frame_interval_ms"])}


def _analyse(frames: list[np.ndarray]) -> list[list[dict]]:
    """Per frame: detect the largest face, check liveness; the last frame is also
    embedded. Imported lazily so the models load on first scan.
    Faces smaller than the kiosk minimum are returned with too_small=True."""
    from app.services.liveness import verify_window
    from app.services.settings_service import get_many
    min_px = get_many(["kiosk_min_face_px"])["kiosk_min_face_px"]
    return verify_window(frames, min_face_px=min_px)


def _log_liveness(faces: list[dict], entrance_name: str, state: str) -> None:
    """TEMPORARY (liveness investigation, November 2026): one line per frame of each
    judged scan in logs/liveness/<date>.log with the liveness score parts. Numbers
    only: no image, no embedding, no employee ID. Not the audit log. Git-ignored
    (*.log). Remove once the liveness fix is measured."""
    if not faces or not all(f.get("liveness") for f in faces):
        return
    try:
        from app.core.config import settings
        folder = settings.liveness_log_dir
        folder.mkdir(parents=True, exist_ok=True)
        now = timeutil.now()
        fmt = lambda v: "" if v is None else f"{v:.4f}"
        window_min = min(f["liveness"]["conf"] for f in faces)
        path = folder / f"{now:%Y%m%d}.log"
        new = not path.exists()
        with path.open("a", encoding="utf-8") as out:
            if new:
                out.write("time,entrance,state,frame,face_px,model_score,attack_score,penalties,"
                          "final_score,window_min,threshold\n")
            for i, face in enumerate(faces, 1):
                d = face["liveness"]
                parts = ";".join(f"{k}={v:.2f}" for k, v in (d.get("breakdown") or {}).items() if v)
                out.write(",".join([timeutil.iso(now), entrance_name, state, f"{i}/{len(faces)}",
                                    str(face.get("face_px", "")), fmt(d.get("model")), fmt(d.get("attack")),
                                    parts or "none", fmt(d.get("conf")), fmt(window_min),
                                    fmt(d.get("threshold"))]) + "\n")
    except Exception as e:  # never let the debug log break a scan
        logger.warning(f"[Kiosk] liveness score log failed: {e}")


def _borderline_limit(faces: list[dict]) -> float:
    """Lowest window score that counts as clearly live: threshold plus the borderline margin."""
    from app.core.config import settings
    from app.services.settings_service import get_many, get_setting
    threshold = get_setting("anti_spoofing_threshold", fallback=settings.anti_spoofing_threshold)
    margin = get_many(["liveness_borderline_margin"])["liveness_borderline_margin"]
    return float(threshold) + margin


def _identify(embedding: np.ndarray) -> dict:
    from app.services.face_recognizer import faceRecognizer
    return faceRecognizer.identify(embedding)


def scan(images: list[bytes], entrance: str) -> dict:
    """Run one kiosk scan on a liveness window of frames and return the state for
    the kiosk screen. Every frame must show a live face: the window is judged by
    its LOWEST liveness score, so one lucky frame cannot pass a photo or screen."""
    started = time.perf_counter()
    try:
        entrance_name = resolve_entrance(entrance)
    except AttendanceError as e:
        raise KioskError(e.message)
    images = [b for b in (images or []) if b]
    locked = _seconds_locked(entrance_name)
    if locked:
        # Refused before any frame is analysed; not a scan attempt, so not logged.
        return {"state": "locked", "message": MESSAGES["locked"], "lockout_seconds": locked,
                "entrance": entrance_name, "door_unlocked": False,
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
                "server_time": timeutil.iso(timeutil.now())}
    if not images:
        raise KioskError("No camera image was received.")
    need = window_settings()["frames"]
    if len(images) != need:
        raise KioskError(f"The kiosk must send {need} camera frames per scan; it sent {len(images)}. "
                         "Reload the kiosk page.")
    if len(images) > MAX_FRAMES or any(len(b) > MAX_FRAME_BYTES for b in images):
        raise KioskError("Camera image is too large.")

    frames = [cv2.imdecode(np.frombuffer(b, dtype=np.uint8), cv2.IMREAD_COLOR) for b in images]
    del images
    if any(f is None for f in frames):
        frames.clear()
        raise KioskError("The camera image could not be read.")
    try:
        per_frame = _analyse(frames)
    finally:
        frames.clear()  # the frames are never kept

    judged = None  # the faces whose liveness was checked (for the temporary score log)

    def done(result: dict) -> dict:
        if judged is not None:
            _log_liveness(judged, entrance_name, result["state"])
        lock_for = _count_result(entrance_name, result["state"])
        if lock_for:
            result["lockout_seconds"] = lock_for  # this failure locked the kiosk
        result.setdefault("message", MESSAGES[result["state"]])
        result.setdefault("entrance", entrance_name)
        result.setdefault("door_unlocked", False)
        result["elapsed_ms"] = int((time.perf_counter() - started) * 1000)  # NFR1, informal
        # lets the kiosk correct its live timer if the kiosk's own clock is off
        result["server_time"] = timeutil.iso(timeutil.now())
        return result

    faces = [f[0] if f else None for f in per_frame]  # verify_frame keeps only the largest face
    if all(f is None for f in faces):
        # Nothing to judge yet: not logged as a scan attempt, the kiosk simply keeps looking.
        return done({"state": "no_face"})
    if any(f is None for f in faces):
        # The face was lost in part of the window: judge only a complete window. Not logged.
        return done({"state": "no_face", "message": HOLD_STILL, "hint": "hold_still"})
    if any(f.get("too_small") for f in faces):
        # Too far away to judge fairly: not a scan attempt, so not logged.
        return done({"state": "no_face", "message": MOVE_CLOSER, "hint": "move_closer"})
    judged = faces
    window_min = min(f["confidence"] for f in faces)
    if not all(f["is_live"] for f in faces):
        attendance_service.log_scan("spoof_detected", entrance_name, score=window_min)
        logger.info(f"[Kiosk] Spoof detected · {entrance_name} · window min {window_min:.2f}")
        return done({"state": "spoof_detected"})
    if window_min < _borderline_limit(faces):
        # Just above the threshold: too close to call, so not live (report fallback: front desk).
        # Logged like any failed liveness check (scan_log spoof_detected and audit spoof_attempt).
        attendance_service.log_scan("spoof_detected", entrance_name, score=window_min)
        logger.info(f"[Kiosk] Borderline liveness · {entrance_name} · window min {window_min:.2f}")
        return done({"state": "spoof_detected", "borderline": True, "message": MESSAGES["borderline"]})

    match = _identify(faces[-1]["embedding"])  # only the last frame is embedded
    if not match["matched"]:
        attendance_service.log_scan("not_identified", entrance_name, score=match.get("score"))
        return done({"state": "not_identified", "tips": NOT_IDENTIFIED_TIPS})

    result = attendance_service.record_identified_scan(match["employee_id"], entrance_name, score=match["score"])
    logger.info(f"[Kiosk] {result['state']} · {match['employee_id']} · {entrance_name}")
    return done(result)


def checkout(employee_id: str, scan_token: str) -> dict:
    result = attendance_service.checkout((employee_id or "").strip().upper(), scan_token)
    result.setdefault("message", MESSAGES[result["state"]])
    return result
