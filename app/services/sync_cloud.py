# app/services/sync_cloud.py
# FaceTrack hybrid split, cloud side.
#   receive_events(): store each office event once (sync_inbox, keyed by event_id) and apply
#                     it to long-term attendance, employee face status or the audit log.
#   queue_command():  add a non-biometric admin command for the office to pull.
# In the office and single-process roles queue_command() does nothing.
import json
import uuid

from app.core import timeutil, zone
from app.core.database import get_db
from app.core.logger import get_logger
from app.services import audit_service
from app.services.sync_contract import check_command, check_event

logger = get_logger(__name__)


# ── Commands (cloud -> office) ───────────────────────────────────────────────

def queue_command(conn, kind: str, **fields) -> str | None:
    """Queue one command in the caller's transaction (cloud only). Returns its command_id."""
    if not zone.is_cloud():
        return None
    cmd = {"command_id": str(uuid.uuid4()), "type": kind, **fields}
    check_command(cmd)
    conn.execute("INSERT INTO commands (command_id, type, payload, created_at) VALUES (?, ?, ?, ?)",
                 (cmd["command_id"], kind, json.dumps(cmd, sort_keys=True), timeutil.iso(timeutil.now())))
    return cmd["command_id"]


def queue_employee(conn, employee_id: str) -> str | None:
    """Queue the office copy of one employee (details and consent flags, nothing else)."""
    if not zone.is_cloud():
        return None
    row = conn.execute("SELECT * FROM employees WHERE employee_id = ?", (employee_id,)).fetchone()
    if row is None:
        return None
    return queue_command(conn, "employee_upsert", employee_id=row["employee_id"], full_name=row["full_name"],
                         department=row["department"], role=row["role"], consent_status=row["consent_status"],
                         identity_checked=bool(row["identity_checked"]), deleted=row["deleted_at"] is not None)


def snapshot_employees() -> int:
    """On first start of a cloud with existing employees and no commands yet (for example
    after the sample data was seeded), queue every employee so the office copy is complete."""
    if not zone.is_cloud():
        return 0
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM commands LIMIT 1").fetchone():
            return 0
        ids = [r[0] for r in conn.execute("SELECT employee_id FROM employees ORDER BY employee_id").fetchall()]
        for emp in ids:
            queue_employee(conn, emp)
    return len(ids)


def list_commands(after: int, limit: int = 100) -> list[dict]:
    with get_db() as conn:
        rows = conn.execute("SELECT id, payload FROM commands WHERE id > ? ORDER BY id LIMIT ?",
                            (after, limit)).fetchall()
    out = []
    for r in rows:
        cmd = json.loads(r["payload"])
        check_command(cmd)   # never hand out anything off the allow-list
        out.append({"id": r["id"], "command": cmd})
    return out


# ── Events (office -> cloud) ─────────────────────────────────────────────────

AUDIT_FOR_EVENT = {
    "spoof_detected": ("spoof_attempt", "Live face not detected; door kept locked"),
    "kiosk_lockout": ("kiosk_lockout", "Repeated failed scans; kiosk locked"),
    "face_registered": ("register_employee", "Face template created in the office zone; photos discarded"),
    "face_replaced": ("replace_face_data", "Face template replaced in the office zone; photos discarded"),
}


def receive_events(events: list[dict]) -> list[str]:
    """Validate every event first (all or nothing), then apply each new one exactly once.
    Returns the event_ids now stored (new and already-seen), for the office to mark sent."""
    for e in events:
        check_event(e)
    accepted = []
    for e in events:
        with get_db() as conn:
            new = conn.execute(
                "INSERT INTO sync_inbox (event_id, received_at, payload) VALUES (?, ?, ?) "
                "ON CONFLICT (event_id) DO NOTHING RETURNING event_id",
                (e["event_id"], timeutil.iso(timeutil.now()), json.dumps(e, sort_keys=True))).fetchone()
            if new:
                _apply_event(conn, e)
        accepted.append(e["event_id"])
    return accepted


def _apply_event(conn, e: dict) -> None:
    status, emp, ts = e["status"], e["employee_id"], e["timestamp"]
    if emp and status in ("checked_in", "checked_out", "face_registered", "face_replaced", "face_deleted"):
        if not conn.execute("SELECT 1 FROM employees WHERE employee_id = ?", (emp,)).fetchone():
            logger.warning(f"[Sync] Event {status} for unknown employee {emp} kept in the inbox only")
            return
    if status == "checked_in":
        conn.execute(
            "INSERT INTO attendance (employee_id, date, entrance_id, clock_in, source) VALUES (?, ?, ?, ?, 'face') "
            "ON CONFLICT (employee_id, date) DO NOTHING", (emp, ts[:10], e["entrance"], ts))
    elif status == "checked_out":
        conn.execute(
            "UPDATE attendance SET clock_out = ?, "
            "status = CASE WHEN status = 'Manually entered' THEN status ELSE 'Complete' END "
            "WHERE employee_id = ? AND date = ? AND clock_out IS NULL AND clock_in < ?",
            (ts, emp, ts[:10], ts))
    elif status in ("face_registered", "face_replaced"):
        conn.execute("UPDATE employees SET face_status = 'registered' WHERE employee_id = ?", (emp,))
    elif status == "face_deleted":
        conn.execute("UPDATE employees SET face_status = 'not_registered' WHERE employee_id = ?", (emp,))
    if status in AUDIT_FOR_EVENT:
        action, reason = AUDIT_FOR_EVENT[status]
        audit_service.log_action(action, actor_admin_id=e["actor_admin_id"], target=e["entrance"] or emp,
                                 reason=f"{reason} (office event {ts})", conn=conn)

