# app/services/face_recognizer.py
# FAISS 1:N matching (adapted from the senior's FaceRecognizer).
#
# Changed for FaceTrack: the index is built in memory from the decrypted
# face_templates (one per employee) and is never written to disk, so no
# unencrypted embedding is stored (NFR3, DR7). Matches are looked up in the
# new employees table. The similarity threshold still comes from the senior's
# settings service, so it stays adjustable.
import threading

import faiss
import numpy as np

from app.core.config import settings
from app.core.database import get_db
from app.core.logger import get_logger
from app.services.face_templates import load_all_templates
from app.services.settings_service import get_setting

logger = get_logger(__name__)
EMBEDDING_DIM = 512


class FaceRecognizer:
    def __init__(self):
        self.index: faiss.IndexFlatIP | None = None
        self.ids: list[str] = []          # FAISS position -> employee_id
        self._lock = threading.Lock()
        self._loaded = False

    # ─ Internal helpers ─

    def _load(self):
        """Build the FAISS index from the encrypted templates in the database."""
        templates = load_all_templates()
        index = faiss.IndexFlatIP(EMBEDDING_DIM)
        if templates:
            index.add(np.stack([self._normalise(v) for _, v in templates]))
        with self._lock:
            self.index = index
            self.ids = [emp for emp, _ in templates]
            self._loaded = True
        logger.info(f"[FaceRecognizer] In-memory FAISS index built · {index.ntotal} face(s)")

    @staticmethod
    def _normalise(embedding: np.ndarray) -> np.ndarray:
        """L2-normalise so inner product == cosine similarity."""
        embedding = np.asarray(embedding, dtype=np.float32)
        norm = np.linalg.norm(embedding)
        if norm == 0:
            return embedding
        return (embedding / norm).astype(np.float32)

    # ─ Public API ─

    def reload(self):
        """Rebuild after a face is registered, replaced or deleted."""
        self._load()

    def identify(self, embedding: np.ndarray) -> dict:
        """
        Match a 512-dim face embedding against the registered templates.

        Returns:
            matched (bool), score (float), employee_id, full_name, department (or None).
            Also returns the senior's keys name / company_id / person_id for the
            legacy camera script.
        """
        if not self._loaded:
            self._load()

        unknown = {
            "matched": False, "score": 0.0,
            "employee_id": None, "full_name": None, "department": None,
            "name": "Unknown", "company_id": None, "person_id": None,
        }

        with self._lock:
            index, ids = self.index, list(self.ids)
        if index is None or index.ntotal == 0:
            logger.warning("[FaceRecognizer] No registered faces, cannot identify")
            return unknown

        query = self._normalise(embedding).reshape(1, -1)
        scores, positions = index.search(query, k=1)
        score, pos = float(scores[0][0]), int(positions[0][0])

        # Threshold from DB (admin setting) -> fallback to config.py
        threshold = get_setting("similarity_threshold", fallback=settings.similarity_threshold)
        if pos < 0 or pos >= len(ids) or score < threshold:
            return {**unknown, "score": round(score, 4)}

        with get_db() as conn:
            row = conn.execute(
                "SELECT employee_id, full_name, department FROM employees "
                "WHERE employee_id = ? AND deleted_at IS NULL", (ids[pos],)
            ).fetchone()
        if row is None:
            return {**unknown, "score": round(score, 4)}

        logger.info(f"[FaceRecognizer] Identified {row['employee_id']} · score={score:.4f}")
        return {
            "matched": True, "score": round(score, 4),
            "employee_id": row["employee_id"], "full_name": row["full_name"],
            "department": row["department"],
            "name": row["full_name"], "company_id": row["employee_id"], "person_id": row["employee_id"],
        }


faceRecognizer = FaceRecognizer()
