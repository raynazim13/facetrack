# app/services/sync_outbox.py
# FaceTrack hybrid split, office side: write events to the transactional outbox.
# emit() is called inside the same database transaction as the change it reports, so the
# event exists if and only if the change was saved. Sending happens later
# (app/services/sync_office.py). In the cloud and single-process roles emit() does nothing.
import json
import uuid

from app.core import timeutil, zone
from app.services.sync_contract import EVENT_FIELDS, check_event

# Office audit actions become events for the cloud's audit log (the office has no audit_log).
AUDIT_TO_EVENT = {
    "spoof_attempt": "spoof_detected",
    "kiosk_lockout": "kiosk_lockout",
    "register_employee": "face_registered",
    "replace_face_data": "face_replaced",
    "delete_face_data": "face_deleted",
}
ENTRANCE_EVENTS = ("spoof_detected", "kiosk_lockout")


def emit(conn, status: str, employee_id: str | None = None, entrance: str | None = None,
         direction: str | None = None, timestamp: str | None = None,
         actor_admin_id: int | None = None) -> str | None:
    """Queue one event (office only). Returns its event_id."""
    if not zone.is_office():
        return None
    event = {"event_id": str(uuid.uuid4()), "employee_id": employee_id,
             "timestamp": timestamp or timeutil.iso(timeutil.now()), "direction": direction,
             "entrance": entrance, "status": status, "actor_admin_id": actor_admin_id}
    check_event(event)
    assert set(event) == EVENT_FIELDS
    conn.execute("INSERT INTO outbox (event_id, payload, created_at) VALUES (?, ?, ?)",
                 (event["event_id"], json.dumps(event, sort_keys=True), timeutil.iso(timeutil.now())))
    _wake()
    return event["event_id"]


def emit_audit(conn, action: str, actor_admin_id: int | None, target: str | None) -> str | None:
    """Office replacement for an audit log write: the cloud records it on arrival."""
    status = AUDIT_TO_EVENT.get(action)
    if status is None:
        raise ValueError(f"Audit action '{action}' is not expected in the office zone")
    if status in ENTRANCE_EVENTS:
        return emit(conn, status, entrance=target)
    return emit(conn, status, employee_id=target, actor_admin_id=actor_admin_id)


def _wake() -> None:
    """Ask the sync worker to send soon, without waiting for it (never blocks a check-in)."""
    from app.services import sync_office
    sync_office.wake()
