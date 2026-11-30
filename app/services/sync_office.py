# app/services/sync_office.py
# FaceTrack hybrid split, office side: the sync worker.
#   push:  send outbox events to cloud-api (POST /internal/events). Retries with back-off
#          while the cloud is down; the cloud keeps each event_id once, so resending is safe.
#   pull:  fetch commands from cloud-api (GET /internal/commands?after=N) and apply them in
#          order. Each command_id is recorded, so a command is never applied twice.
#   prune: drop office attendance older than office_attendance_keep_days once it was sent
#          (the cloud keeps the long-term record).
# The worker runs in a background thread. A check-in only writes to office-db and wakes the
# worker; it never waits for the cloud.
import json
import logging
import threading
from datetime import timedelta

from app.core import timeutil
from app.core.config import settings
from app.core.database import get_db
from app.core.logger import get_logger
from app.services import cloud_client, sync_outbox
from app.services.cloud_client import CloudRefused, CloudUnavailable
from app.services.sync_contract import ContractError, check_command

logger = get_logger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)   # one line per sync call is too noisy

MAX_BACKOFF_SECONDS = 30
BATCH = 100

_wake_event = threading.Event()
_stop_event = threading.Event()
_push_lock = threading.Lock()
_pull_lock = threading.Lock()
_thread: threading.Thread | None = None


def wake() -> None:
    _wake_event.set()


# ── Push (office -> cloud) ───────────────────────────────────────────────────

def pending_count() -> int:
    with get_db() as conn:
        return conn.execute("SELECT COUNT(*) FROM outbox WHERE sent_at IS NULL").fetchone()[0]


def push(force: bool = False) -> int:
    """Send waiting events. force=True ignores the back-off timer. Returns events sent.
    Raises CloudUnavailable when the cloud cannot be reached (the events stay queued)."""
    with _push_lock:
        now = timeutil.iso(timeutil.now())
        with get_db() as conn:
            sql = "SELECT id, event_id, payload, attempts FROM outbox WHERE sent_at IS NULL"
            params: list = []
            if not force:
                sql += " AND (next_try_at IS NULL OR next_try_at <= ?)"
                params.append(now)
            rows = conn.execute(sql + " ORDER BY id LIMIT ?", params + [BATCH]).fetchall()
        if not rows:
            return 0
        events = [json.loads(r["payload"]) for r in rows]
        try:
            body = cloud_client.call("POST", "/internal/events", json={"events": events})
        except (CloudUnavailable, CloudRefused) as e:
            _record_failure(rows, str(e))
            if isinstance(e, CloudRefused):
                logger.error(f"[Sync] Cloud refused {len(rows)} event(s): {e.body}")
                return 0
            raise
        accepted = set(body.get("accepted", []))
        sent_at = timeutil.iso(timeutil.now())
        with get_db() as conn:
            for r in rows:
                if r["event_id"] in accepted:
                    conn.execute("UPDATE outbox SET sent_at = ?, attempts = attempts + 1, last_error = NULL "
                                 "WHERE id = ?", (sent_at, r["id"]))
        logger.info(f"[Sync] Sent {len(accepted)} event(s) to the cloud")
        return len(accepted)


def _record_failure(rows, error: str) -> None:
    now = timeutil.now()
    with get_db() as conn:
        for r in rows:
            wait = min(MAX_BACKOFF_SECONDS, 2 ** min(r["attempts"], 5))
            conn.execute("UPDATE outbox SET attempts = attempts + 1, last_error = ?, next_try_at = ? WHERE id = ?",
                         (error[:300], timeutil.iso(now + timedelta(seconds=wait)), r["id"]))


def flush(timeout_ok: bool = True) -> bool:
    """Try to send everything now (used after face registration, an admin action, so the
    admin list is up to date). Returns False if the cloud could not be reached."""
    try:
        push(force=True)
        return True
    except CloudUnavailable as e:
        logger.warning(f"[Sync] Cloud unreachable, events stay queued: {e}")
        return False


# ── Pull (cloud -> office) ───────────────────────────────────────────────────

def _last_command_id(conn) -> int:
    row = conn.execute("SELECT value FROM sync_state WHERE key = 'last_command_id'").fetchone()
    return int(row["value"]) if row else 0


def pull() -> int:
    """Fetch and apply new commands. Returns how many were applied."""
    with _pull_lock:
        with get_db() as conn:
            after = _last_command_id(conn)
        body = cloud_client.call("GET", "/internal/commands", params={"after": after, "limit": BATCH})
        applied = 0
        for item in body.get("commands", []):
            with get_db() as conn:
                if apply_command(conn, item["id"], item["command"]):
                    applied += 1
                conn.execute("INSERT INTO sync_state (key, value) VALUES ('last_command_id', ?) "
                             "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (str(item["id"]),))
        if applied:
            logger.info(f"[Sync] Applied {applied} command(s) from the cloud")
        return applied


def apply_command(conn, cloud_id: int, cmd: dict) -> bool:
    """Apply one command inside the caller's transaction. False if already applied."""
    check_command(cmd)
    if conn.execute("SELECT 1 FROM applied_commands WHERE command_id = ?", (cmd["command_id"],)).fetchone():
        return False
    kind = cmd["type"]
    reload_faces = False
    if kind == "employee_upsert":
        _upsert_employee(conn, cmd)
        reload_faces = bool(cmd["deleted"])
    elif kind == "employee_deactivate":
        conn.execute("UPDATE employees SET deleted_at = ? WHERE employee_id = ? AND deleted_at IS NULL",
                     (timeutil.iso(timeutil.now()), cmd["employee_id"]))
        reload_faces = _delete_face(conn, cmd["employee_id"], withdrawn=False)
    elif kind == "face_delete":
        reload_faces = _delete_face(conn, cmd["employee_id"], withdrawn=bool(cmd["consent_withdrawn"]))
    elif kind == "manual_entry":
        _apply_manual_entry(conn, cmd)
    conn.execute("INSERT INTO applied_commands (command_id, cloud_id, type, applied_at) VALUES (?, ?, ?, ?)",
                 (cmd["command_id"], cloud_id, kind, timeutil.iso(timeutil.now())))
    if reload_faces:
        _reload_after_commit()
    return True


def _upsert_employee(conn, cmd: dict) -> None:
    now = timeutil.iso(timeutil.now())
    conn.execute(
        "INSERT INTO employees (employee_id, full_name, department, role, consent_status, identity_checked, "
        "created_at, deleted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (employee_id) DO UPDATE SET full_name = excluded.full_name, "
        "department = excluded.department, role = excluded.role, consent_status = excluded.consent_status, "
        "identity_checked = excluded.identity_checked, deleted_at = excluded.deleted_at",
        (cmd["employee_id"], cmd["full_name"], cmd["department"], cmd["role"], cmd["consent_status"],
         1 if cmd["identity_checked"] else 0, now, now if cmd["deleted"] else None))
    if cmd["deleted"]:
        _delete_face(conn, cmd["employee_id"], withdrawn=False)


def _delete_face(conn, employee_id: str, withdrawn: bool) -> bool:
    """Delete the office face template (idempotent) and report it to the cloud."""
    from app.services.face_templates import delete_template
    had = delete_template(conn, employee_id)
    conn.execute("UPDATE employees SET face_status = 'not_registered', consent_status = ?, consent_at = NULL, "
                 "identity_checked = 0, identity_checked_by = NULL WHERE employee_id = ?",
                 ("withdrawn" if withdrawn else "not_given", employee_id))
    if had:
        sync_outbox.emit(conn, "face_deleted", employee_id=employee_id)
        logger.info(f"[Sync] Face data deleted on cloud command · employee_id={employee_id}")
    return had


def _apply_manual_entry(conn, cmd: dict) -> None:
    """Mirror an admin's manual entry into the live store, so the kiosk shows the right
    status today. The reason stays in the cloud; only a fixed note is kept here."""
    if not conn.execute("SELECT 1 FROM employees WHERE employee_id = ?", (cmd["employee_id"],)).fetchone():
        logger.warning(f"[Sync] Manual entry for unknown employee {cmd['employee_id']} skipped")
        return
    conn.execute(
        "INSERT INTO attendance (employee_id, date, entrance_id, clock_in, clock_out, status, source, manual_reason) "
        "VALUES (?, ?, ?, ?, ?, ?, 'manual', 'Entered in the admin portal') "
        "ON CONFLICT (employee_id, date) DO UPDATE SET entrance_id = excluded.entrance_id, "
        "clock_in = excluded.clock_in, clock_out = excluded.clock_out, status = excluded.status, "
        "manual_reason = excluded.manual_reason",
        (cmd["employee_id"], cmd["date"], cmd["entrance"], cmd["clock_in"], cmd["clock_out"], cmd["status"]))


_reload_pending = threading.Event()


def _reload_after_commit() -> None:
    _reload_pending.set()


def _maybe_reload() -> None:
    if _reload_pending.is_set():
        _reload_pending.clear()
        from app.services.face_recognizer import faceRecognizer
        faceRecognizer.reload()


# ── Prune ────────────────────────────────────────────────────────────────────

def prune() -> int:
    """Drop sent events and old attendance from the office store (the cloud has them)."""
    cutoff = (timeutil.today() - timedelta(days=settings.office_attendance_keep_days)).isoformat()
    with get_db() as conn:
        n = conn.execute("DELETE FROM attendance WHERE date < ?", (cutoff,)).rowcount
        conn.execute("DELETE FROM outbox WHERE sent_at IS NOT NULL AND sent_at < ?", (cutoff,))
    return n


# ── Worker ───────────────────────────────────────────────────────────────────

def run_once() -> dict:
    """One sync cycle: push, pull, reload faces if a command changed them."""
    result = {"sent": 0, "applied": 0, "cloud": "up"}
    try:
        result["sent"] = push()
        result["applied"] = pull()
    except CloudUnavailable as e:
        result["cloud"] = f"down ({e})"
    except (CloudRefused, ContractError) as e:
        result["cloud"] = f"refused ({e})"
        logger.error(f"[Sync] {e}")
    finally:
        _maybe_reload()
    return result


def _loop() -> None:
    logger.info(f"[Sync] Worker started · cloud {settings.cloud_api_url}")
    last_prune = None
    was_down = False
    while not _stop_event.is_set():
        result = run_once()
        down = result["cloud"] != "up"
        if down != was_down:
            logger.warning(f"[Sync] Cloud {result['cloud']}") if down else logger.info("[Sync] Cloud reachable again")
            was_down = down
        if last_prune != timeutil.today():
            try:
                prune()
                last_prune = timeutil.today()
            except Exception as e:  # pragma: no cover
                logger.warning(f"[Sync] prune failed: {e}")
        if _wake_event.wait(settings.sync_interval_seconds):
            _wake_event.clear()
            _stop_event.wait(0.1)   # let the transaction that woke us commit first


def start() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop_event.clear()
    _thread = threading.Thread(target=_loop, name="facetrack-sync", daemon=True)
    _thread.start()


def stop() -> None:
    _stop_event.set()
    _wake_event.set()
