# app/services/face_templates.py
# FaceTrack: storage of face templates (DR7).
# One encrypted embedding per employee. Saving again replaces it (FR16).
# Embeddings are encrypted before they reach the database and decrypted only
# in memory (for example to build the FAISS search index).
import sqlite3

import numpy as np

from app.core.database import get_db, now_iso
from app.core.security import decrypt_embedding, encrypt_embedding


def save_template(conn: sqlite3.Connection, employee_id: str, embedding: np.ndarray) -> None:
    """Insert or replace the single active template for an employee."""
    conn.execute(
        "INSERT INTO face_templates (employee_id, embedding, created_at) VALUES (?, ?, ?) "
        "ON CONFLICT (employee_id) DO UPDATE SET embedding = excluded.embedding, "
        "created_at = excluded.created_at",
        (employee_id, encrypt_embedding(embedding), now_iso()),
    )


def delete_template(conn: sqlite3.Connection, employee_id: str) -> bool:
    cur = conn.execute("DELETE FROM face_templates WHERE employee_id = ?", (employee_id,))
    return cur.rowcount > 0


def load_all_templates() -> list[tuple[str, np.ndarray]]:
    """Decrypt every active template of a non-deleted employee.
    Returned in a stable order (by employee_id) for building the FAISS index."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT t.employee_id, t.embedding FROM face_templates t "
            "JOIN employees e ON e.employee_id = t.employee_id "
            "WHERE e.deleted_at IS NULL ORDER BY t.employee_id"
        ).fetchall()
    return [(r["employee_id"], decrypt_embedding(r["embedding"])) for r in rows]
