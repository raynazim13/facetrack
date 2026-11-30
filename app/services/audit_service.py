# app/services/audit_service.py
# FaceTrack: append-only audit log (DR19, NFR8).
# There are deliberately no update or delete functions. Each row stores the
# hash of the previous row, so verify_chain() detects any edited or removed row.
import hashlib
import json
import sqlite3
import threading

from app.core.database import AUDIT_ACTIONS, get_db, now_iso

GENESIS_HASH = "0" * 64
_write_lock = threading.Lock()  # keeps the chain linear within this process


def _row_hash(prev_hash: str, timestamp: str, actor_admin_id, action: str, target, reason) -> str:
    payload = json.dumps(
        [prev_hash, timestamp, actor_admin_id, action, target, reason],
        ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _append(conn: sqlite3.Connection, action, actor_admin_id, target, reason) -> int:
    last = conn.execute("SELECT row_hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    prev_hash = last["row_hash"] if last else GENESIS_HASH
    ts = now_iso()
    h = _row_hash(prev_hash, ts, actor_admin_id, action, target, reason)
    return conn.execute(
        "INSERT INTO audit_log (timestamp, actor_admin_id, action, target, reason, prev_hash, row_hash) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (ts, actor_admin_id, action, target, reason, prev_hash, h),
    ).fetchone()[0]


def log_action(
    action: str,
    actor_admin_id: int | None = None,
    target: str | None = None,
    reason: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Append one audit entry. Pass `conn` to write inside the caller's transaction,
    so the audit row is saved only if the audited change is saved too."""
    if action not in AUDIT_ACTIONS:
        raise ValueError(f"Unknown audit action '{action}'")
    from app.core import zone
    if zone.is_office():
        # Hybrid split: the audit log lives in the cloud. The office queues an allow-listed
        # event (no reason text) and the cloud appends the audit row when it arrives.
        from app.services import sync_outbox
        if conn is not None:
            sync_outbox.emit_audit(conn, action, actor_admin_id, target)
        else:
            with get_db() as own:
                sync_outbox.emit_audit(own, action, actor_admin_id, target)
        return 0
    with _write_lock:
        if conn is not None:
            return _append(conn, action, actor_admin_id, target, reason)
        with get_db() as own:
            return _append(own, action, actor_admin_id, target, reason)


def list_audit(limit: int = 200, offset: int = 0, action: str | None = None) -> list[dict]:
    """Read-only listing, newest first, with the admin username joined in."""
    sql = (
        "SELECT a.id, a.timestamp, a.actor_admin_id, u.username AS actor_username, "
        "a.action, a.target, a.reason FROM audit_log a "
        "LEFT JOIN users u ON u.id = a.actor_admin_id"
    )
    params: list = []
    if action:
        sql += " WHERE a.action = ?"
        params.append(action)
    sql += " ORDER BY a.id DESC LIMIT ? OFFSET ?"
    params += [limit, offset]
    with get_db() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def verify_chain() -> dict:
    """Recompute every hash. Returns {"ok": bool, "checked": n, "first_bad_id": id | None}."""
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM audit_log ORDER BY id ASC").fetchall()
    prev = GENESIS_HASH
    for r in rows:
        expected = _row_hash(prev, r["timestamp"], r["actor_admin_id"], r["action"], r["target"], r["reason"])
        if r["prev_hash"] != prev or r["row_hash"] != expected:
            return {"ok": False, "checked": len(rows), "first_bad_id": r["id"]}
        prev = r["row_hash"]
    return {"ok": True, "checked": len(rows), "first_bad_id": None}
