# app/services/enrollment.py
# FaceTrack enrollment (adapted from the senior's enrollment service).
#
# What changed from the original and why:
#   - Photos are decoded in memory and never written to disk. Nothing is kept
#     after the embedding is created (DR6, NFR3). The senior's photo folders,
#     enrollment_images and embedding_sessions tables are no longer used.
#   - One encrypted embedding per employee in face_templates (DR7). Registering
#     again replaces it (FR16). No session averaging across days.
#   - Each photo must show exactly one clear face, otherwise it is rejected (FR9).
#   - Consent and identity check must be recorded before photos are processed (DR8, DR9).
#   - The FAISS index is built in memory from the decrypted templates
#     (see face_recognizer.py) and is not saved to disk unencrypted.
# Kept from the senior's code: InsightFace embedding extraction, L2 normalisation,
# choosing faces by bounding-box area.
import shutil

import cv2
import numpy as np

from app.core.config import settings
from app.core.database import connect, get_db, now_iso, table_names
from app.core.logger import get_logger
from app.core import zone
from app.services import audit_service, sync_cloud
from app.services.face_templates import delete_template, save_template

logger = get_logger(__name__)

EMBEDDING_DIM = 512
ALLOWED_PHOTO_TYPES = {".jpg", ".jpeg", ".png"}   # DR6: JPEG or PNG
MAX_PHOTO_BYTES = 10 * 1024 * 1024
PHOTO_SLOTS = ("front", "left", "right")          # front required, left and right optional
MIN_DET_SCORE = 0.6     # detector confidence for a face to count as "clear"
MIN_FACE_PX = 80        # shortest side of the face box, in pixels


class EnrollmentError(Exception):
    """Raised with a user-facing message and an HTTP-style status code."""

    def __init__(self, message: str, status: int = 422, photos: list | None = None,
                 fields: dict | None = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.photos = photos or []   # per-photo accepted / rejected feedback
        self.fields = fields or {}   # per-field validation messages


# - Database (kept for senior modules that still import it) -

def _get_conn():
    """Senior's connection helper, now pointing at the FaceTrack database (SQLite or
    PostgreSQL). Only the senior's unused modules still import it. Callers must close it."""
    return connect()


def purge_legacy_face_data() -> None:
    """Remove face data stored by the senior's version: saved photos on disk,
    their image records, unencrypted session embeddings and the FAISS file.
    Safe to run on every startup."""
    with get_db() as conn:
        tables = table_names(conn)
        for t in ("enrollment_images", "embedding_sessions", "persons"):
            if t in tables:
                conn.execute(f"DROP TABLE {t}")
                logger.info(f"[Enrollment] Dropped legacy table '{t}' (photos and unencrypted embeddings)")
    if settings.enrollment_dir.exists():
        shutil.rmtree(settings.enrollment_dir, ignore_errors=True)
        logger.info(f"[Enrollment] Deleted legacy photo folder {settings.enrollment_dir}")
    if settings.index_path.exists():
        settings.index_path.unlink()
        logger.info("[Enrollment] Deleted legacy unencrypted FAISS index file")


# - Embedding helpers -

def _normalise(embedding: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(embedding)
    return (embedding / norm).astype(np.float32) if norm > 0 else embedding.astype(np.float32)


def _detect_faces(img: np.ndarray) -> list:
    """Run InsightFace. Imported lazily so tests can mock this without loading models."""
    from app.services.face_analyzer import faceAnalyzer
    return faceAnalyzer.app.get(img)


def _face_area(f) -> float:
    return float((f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))


def check_photo(slot: str, filename: str, data: bytes) -> tuple[dict, np.ndarray | None]:
    """Validate one uploaded photo in memory and return (feedback, embedding or None).
    The bytes are only decoded in memory; nothing is written to disk."""
    result = {"slot": slot, "filename": filename, "accepted": False, "reason": ""}
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
    if ext not in ALLOWED_PHOTO_TYPES:
        result["reason"] = "Use a JPEG or PNG photo."
        return result, None
    if len(data) > MAX_PHOTO_BYTES:
        result["reason"] = "Photo is larger than 10 MB."
        return result, None

    img = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        result["reason"] = "The file could not be read as an image."
        return result, None

    try:
        faces = _detect_faces(img)
    finally:
        del img
    clear = [
        f for f in faces
        if float(getattr(f, "det_score", 1.0)) >= MIN_DET_SCORE
        and min(f.bbox[2] - f.bbox[0], f.bbox[3] - f.bbox[1]) >= MIN_FACE_PX
    ]
    if not faces:
        result["reason"] = "No face found. Use a well-lit photo facing the camera."
    elif len(clear) > 1:
        result["reason"] = "More than one face found. Use a photo of the employee only."
    elif not clear:
        result["reason"] = "Face is too small or unclear. Move closer and improve lighting."
    elif clear[0].embedding is None:
        result["reason"] = "Face could not be processed. Try another photo."
    else:
        result["accepted"] = True
        result["reason"] = "One clear face found."
        return result, _normalise(np.asarray(clear[0].embedding, dtype=np.float32))
    return result, None


# - Employee lookup -

def _get_employee(conn, employee_id: str):
    row = conn.execute(
        "SELECT * FROM employees WHERE employee_id = ? AND deleted_at IS NULL", (employee_id,)
    ).fetchone()
    if row is None:
        raise EnrollmentError(f"Employee '{employee_id}' not found.", status=404)
    return row


def record_consent_and_identity(employee_id: str, admin_id: int,
                                consent_confirmed: bool, identity_checked: bool) -> None:
    """Record consent (DR8) and identity check (DR9) before any photo is processed.
    Values already recorded are kept. Saved in its own transaction so the record
    exists even if the photos are later rejected."""
    with get_db() as conn:
        emp = _get_employee(conn, employee_id)
        if consent_confirmed and emp["consent_status"] != "given":
            conn.execute(
                "UPDATE employees SET consent_status = 'given', consent_at = ? WHERE employee_id = ?",
                (now_iso(), employee_id),
            )
        if identity_checked and not emp["identity_checked"]:
            conn.execute(
                "UPDATE employees SET identity_checked = 1, identity_checked_by = ? WHERE employee_id = ?",
                (admin_id, employee_id),
            )
        sync_cloud.queue_employee(conn, employee_id)   # hybrid: office copy of the flags


def register_face(employee_id: str, photos: dict[str, tuple[str, bytes]],
                  admin_id: int, replace: bool = False) -> dict:
    """Create (or replace) the employee's single face template from 1 to 3 photos.

    photos: {"front": (filename, bytes), "left": ..., "right": ...}; front required.
    Every photo given must pass, otherwise nothing is stored and the per-photo
    feedback is returned so the admin can fix it. Photo bytes are dropped
    as soon as the embedding is made."""
    if not zone.has_face_data():
        raise EnrollmentError("Face photos are processed in the office zone only.", status=421)
    unknown = set(photos) - set(PHOTO_SLOTS)
    if unknown:
        raise EnrollmentError(f"Unknown photo slot(s): {', '.join(sorted(unknown))}.")
    if "front" not in photos:
        raise EnrollmentError("A front-facing photo is required.")

    with get_db() as conn:
        emp = _get_employee(conn, employee_id)
        if emp["consent_status"] != "given":
            raise EnrollmentError("Record the employee's consent before uploading photos.", status=409)
        if not emp["identity_checked"]:
            raise EnrollmentError("Confirm the employee's identity before uploading photos.", status=409)
        if replace and emp["face_status"] != "registered":
            raise EnrollmentError("This employee has no face data to replace. Register instead.", status=409)
        if not replace and emp["face_status"] == "registered":
            raise EnrollmentError("Face data already registered. Use Replace face photos.", status=409)

    feedback, embeddings = [], []
    for slot in PHOTO_SLOTS:
        if slot not in photos:
            continue
        filename, data = photos.pop(slot)
        result, emb = check_photo(slot, filename, data)
        del data  # drop the photo bytes immediately (DR6)
        feedback.append(result)
        if emb is not None:
            embeddings.append(emb)
    photos.clear()

    if any(not p["accepted"] for p in feedback):
        raise EnrollmentError("Some photos were rejected. Nothing was saved.", photos=feedback)

    template = _normalise(np.mean(embeddings, axis=0))
    action = "replace_face_data" if replace else "register_employee"
    with get_db() as conn:
        save_template(conn, employee_id, template)
        conn.execute("UPDATE employees SET face_status = 'registered' WHERE employee_id = ?", (employee_id,))
        audit_service.log_action(
            action, actor_admin_id=admin_id, target=employee_id,
            reason=f"Face template {'replaced' if replace else 'created'} from {len(embeddings)} photo(s); photos discarded",
            conn=conn,
        )
    del embeddings, template

    _reload_recognizer()
    logger.info(f"[Enrollment] Face {'replaced' if replace else 'registered'} · employee_id={employee_id}")
    return {"employee_id": employee_id, "face_status": "registered", "photos": feedback}


def delete_face(employee_id: str, admin_id: int, reason: str | None = None,
                consent_withdrawn: bool = False) -> dict:
    """Delete the face template (FR16). The consent record is closed at the same time
    (DR8: kept until the face data is deleted), so re-registering needs fresh consent."""
    with get_db() as conn:
        emp = _get_employee(conn, employee_id)
        if emp["face_status"] != "registered":
            raise EnrollmentError("This employee has no face data to delete.", status=409)
        if zone.has_face_data():
            delete_template(conn, employee_id)
        # Hybrid split: the cloud holds no template; the office deletes it on this command
        sync_cloud.queue_command(conn, "face_delete", employee_id=employee_id,
                                 consent_withdrawn=bool(consent_withdrawn))
        conn.execute(
            "UPDATE employees SET face_status = 'not_registered', consent_status = ?, consent_at = NULL, "
            "identity_checked = 0, identity_checked_by = NULL WHERE employee_id = ?",
            ("withdrawn" if consent_withdrawn else "not_given", employee_id),
        )
        audit_service.log_action(
            "delete_face_data", actor_admin_id=admin_id, target=employee_id,
            reason=reason or ("Consent withdrawn" if consent_withdrawn else None), conn=conn,
        )
    if zone.has_face_data():
        _reload_recognizer()
    logger.info(f"[Enrollment] Face data deleted · employee_id={employee_id}")
    return {"employee_id": employee_id, "face_status": "not_registered"}


def _reload_recognizer() -> None:
    from app.services.face_recognizer import faceRecognizer
    faceRecognizer.reload()
