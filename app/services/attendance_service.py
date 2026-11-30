# app/services/attendance_service.py
# FaceTrack attendance (replaces the senior's one-row-per-day, no-clock-out version).
#
# Rules (report FR4 to FR8, FR13, DR10 to DR18):
#   - One record per employee per office-local day. First successful scan = clock-in.
#   - A scan while checked in shows the current status and offers Check out
#     (no duplicate record). Check out needs a fresh single-use scan token.
#   - A scan after clock-out returns the day summary and creates nothing.
#   - expected_clock_out = clock_in + 9 h and working duration = clock_out - clock_in
#     are always calculated, never stored or typed in (DR12, DR13).
#   - Stored status: NULL while today's record is open (shown as the display label
#     "Checked in"), "Complete" after check-out, "Missing out" for a past day with no
#     clock-out, "Manually entered" after an admin entry or edit.
#   - "Missing out" is written by mark_missing_out(), which runs at startup and at
#     the start of every attendance query, so stored data is always up to date
#     when it is read or exported.
#   - Times are office-local (Asia/Kuala_Lumpur), see app/core/timeutil.py.
import io
import json
import secrets
import sqlite3
import threading
from datetime import date, timedelta

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from app.core import timeutil
from app.core.config import ENTRANCES, settings
from app.core.database import ATTENDANCE_STATUSES, ENTRANCE_NAMES, SCAN_RESULTS, get_db
from app.core.logger import get_logger
from app.services import audit_service, sync_cloud, sync_outbox

logger = get_logger(__name__)

CHECKED_IN_LABEL = "Checked in"   # display only, never stored
FILTER_STATUSES = list(ATTENDANCE_STATUSES) + [CHECKED_IN_LABEL]


class AttendanceError(Exception):
    def __init__(self, message: str, status: int = 422, fields: dict | None = None, code: str = "invalid"):
        super().__init__(message)
        self.message, self.status, self.fields, self.code = message, status, fields or {}, code


# ── Helpers ──────────────────────────────────────────────────────────────────

def resolve_entrance(value: str) -> str:
    """Accept 'welcome' / 'second' or the full name; return the full name (DR14)."""
    v = (value or "").strip()
    if v.lower() in ENTRANCES:
        return ENTRANCES[v.lower()]
    if v in ENTRANCE_NAMES:
        return v
    raise AttendanceError("Unknown entrance. Use Welcome Door or Second Door.",
                          fields={"entrance": "Choose Welcome Door or Second Door."})


def mark_missing_out(conn: sqlite3.Connection | None = None) -> int:
    """Store "Missing out" on past-day records that have a clock-in and no clock-out
    (FR8). Manual entries keep "Manually entered". Returns rows changed."""
    def run(c):
        cur = c.execute(
            "UPDATE attendance SET status = 'Missing out' "
            "WHERE clock_out IS NULL AND status IS NULL AND date < ?",
            (timeutil.today().isoformat(),),
        )
        if cur.rowcount:
            logger.info(f"[Attendance] Marked {cur.rowcount} record(s) as Missing out")
        return cur.rowcount
    if conn is not None:
        return run(conn)
    with get_db() as own:
        return run(own)


def _status_label(row) -> str:
    """Stored status, or the display label "Checked in" for today's open record."""
    if row["status"]:
        return row["status"]
    return CHECKED_IN_LABEL


def _summary(row, employee) -> dict:
    """Times and derived values for one record (kiosk and admin)."""
    clock_in = timeutil.parse(row["clock_in"])
    clock_out = timeutil.parse(row["clock_out"]) if row["clock_out"] else None
    minutes = timeutil.minutes_between(clock_in, clock_out) if clock_out else None
    return {
        "employee_id": employee["employee_id"],
        "full_name": employee["full_name"],
        "department": employee["department"],
        "date": row["date"],
        "entrance": row["entrance_id"],
        "clock_in": timeutil.iso(clock_in),
        "clock_out": timeutil.iso(clock_out) if clock_out else None,
        "expected_clock_out": timeutil.iso(clock_in + timedelta(hours=settings.required_work_hours)),
        "duration_minutes": minutes,
        "duration": timeutil.format_duration(minutes),
        "status": _status_label(row),
    }


def _employee(conn, employee_id: str):
    row = conn.execute(
        "SELECT employee_id, full_name, department FROM employees "
        "WHERE employee_id = ? AND deleted_at IS NULL", (employee_id,)
    ).fetchone()
    if row is None:
        raise AttendanceError(f"Employee '{employee_id}' not found.", status=404,
                              fields={"employee_id": "Choose an existing employee."})
    return row


# ── Scan log and door events (no image data) ─────────────────────────────────

def log_scan(result: str, entrance: str, employee_id: str | None = None,
             score: float | None = None, conn: sqlite3.Connection | None = None) -> None:
    """DR16: one row per scan. Spoof attempts are also written to the audit log (NFR8)."""
    if result not in SCAN_RESULTS:
        raise ValueError(f"Unknown scan result '{result}'")

    def run(c):
        c.execute("INSERT INTO scan_log (timestamp, entrance_id, result, employee_id, score) "
                  "VALUES (?, ?, ?, ?, ?)",
                  (timeutil.iso(timeutil.now()), entrance, result, employee_id,
                   None if score is None else round(float(score), 4)))
        if result == "spoof_detected":
            audit_service.log_action("spoof_attempt", target=entrance,
                                     reason="Live face not detected; door kept locked", conn=c)
    if conn is not None:
        return run(conn)
    with get_db() as own:
        run(own)


def _unlock_door(conn, entrance: str, employee_id: str) -> None:
    """FR7 simulated: log the unlock signal (DR17). No real door controller."""
    conn.execute("INSERT INTO door_events (timestamp, entrance_id, employee_id, result) "
                 "VALUES (?, ?, ?, 'unlocked_simulated')",
                 (timeutil.iso(timeutil.now()), entrance, employee_id))


# ── Checkout tokens: in memory, 60 s, single use ─────────────────────────────

_tokens: dict[str, dict] = {}
_tokens_lock = threading.Lock()


def _issue_token(employee_id: str, record_id: int) -> str:
    token = secrets.token_urlsafe(24)
    expires = timeutil.now() + timedelta(seconds=settings.scan_token_seconds)
    with _tokens_lock:
        # drop expired tokens so the store cannot grow without limit
        for t in [t for t, v in _tokens.items() if v["expires"] <= timeutil.now()]:
            del _tokens[t]
        _tokens[token] = {"employee_id": employee_id, "record_id": record_id, "expires": expires}
    return token


def _consume_token(token: str, employee_id: str) -> dict:
    """Remove the token whatever happens (single use), then check it."""
    with _tokens_lock:
        data = _tokens.pop(token or "", None)
    if data is None:
        raise AttendanceError("Please scan your face again to check out.", status=403, code="invalid_token")
    if data["expires"] <= timeutil.now():
        raise AttendanceError("That scan has expired. Please scan your face again to check out.",
                              status=403, code="expired_token")
    if data["employee_id"] != employee_id:
        raise AttendanceError("Please scan your face again to check out.", status=403, code="invalid_token")
    return data


# ── Kiosk flow ───────────────────────────────────────────────────────────────

def record_identified_scan(employee_id: str, entrance: str, score: float | None = None) -> dict:
    """Called after a live, matched face. Returns the kiosk state and details:
    checked_in, already_checked_in (with a checkout token) or already_checked_out.
    Every successful identification unlocks the entrance door (FR7, simulated)."""
    entrance = resolve_entrance(entrance)
    now = timeutil.now()
    today = now.date().isoformat()
    with get_db() as conn:
        mark_missing_out(conn)
        emp = _employee(conn, employee_id)
        row = conn.execute("SELECT * FROM attendance WHERE employee_id = ? AND date = ?",
                           (employee_id, today)).fetchone()

        if row is None:
            new_id = conn.execute(
                "INSERT INTO attendance (employee_id, date, entrance_id, clock_in, source) "
                "VALUES (?, ?, ?, ?, 'face') RETURNING id",
                (employee_id, today, entrance, timeutil.iso(now)),
            ).fetchone()[0]
            row = conn.execute("SELECT * FROM attendance WHERE id = ?", (new_id,)).fetchone()
            state, scan_result = "checked_in", "identified"
            # Hybrid split: queued in the same transaction, sent later (never waits on the cloud)
            sync_outbox.emit(conn, "checked_in", employee_id=employee_id, entrance=entrance,
                             direction="in", timestamp=row["clock_in"])
        elif row["clock_out"] is None:
            state, scan_result = "already_checked_in", "already_checked_in"
        else:
            state, scan_result = "already_checked_out", "identified"

        log_scan(scan_result, entrance, employee_id, score, conn=conn)
        _unlock_door(conn, entrance, employee_id)

        # First-time guide is offered once, after the first successful identification (DR20)
        offer_guide = False
        if state == "checked_in":
            flag = conn.execute("SELECT guide_offered FROM employees WHERE employee_id = ?",
                                (employee_id,)).fetchone()
            if flag and not flag["guide_offered"]:
                conn.execute("UPDATE employees SET guide_offered = 1 WHERE employee_id = ?", (employee_id,))
                offer_guide = True

    result = {"state": state, **_summary(row, emp), "scan_entrance": entrance,
              "door_unlocked": True, "offer_guide": offer_guide}
    if state == "already_checked_in":
        # duration so far, for the kiosk screen only (not exposed to admins, NFR11)
        result["working_minutes_so_far"] = timeutil.minutes_between(timeutil.parse(row["clock_in"]), now)
        result["working_duration_so_far"] = timeutil.format_duration(result["working_minutes_so_far"])
        result["scan_token"] = _issue_token(employee_id, row["id"])
        result["token_expires_in"] = settings.scan_token_seconds
    return result


def checkout(employee_id: str, token: str) -> dict:
    """Set clock_out = now for the record the token was issued for."""
    data = _consume_token(token, employee_id)
    now = timeutil.now()
    with get_db() as conn:
        emp = _employee(conn, employee_id)
        row = conn.execute("SELECT * FROM attendance WHERE id = ?", (data["record_id"],)).fetchone()
        if row is None:
            raise AttendanceError("No check-in found for today.", status=404)
        if row["clock_out"] is not None:
            return {"state": "already_checked_out", **_summary(row, emp)}
        if now <= timeutil.parse(row["clock_in"]):
            raise AttendanceError("Please wait a moment and try again.", status=409)
        new_status = row["status"] if row["status"] == "Manually entered" else "Complete"
        conn.execute("UPDATE attendance SET clock_out = ?, status = ? WHERE id = ?",
                     (timeutil.iso(now), new_status, row["id"]))
        sync_outbox.emit(conn, "checked_out", employee_id=employee_id, entrance=row["entrance_id"],
                         direction="out", timestamp=timeutil.iso(now))
        row = conn.execute("SELECT * FROM attendance WHERE id = ?", (row["id"],)).fetchone()
    return {"state": "checked_out", **_summary(row, emp), "door_unlocked": True}


# ── Admin: manual entry (FR13, FR19, DR18) ───────────────────────────────────

def _snapshot(row) -> dict:
    return {k: row[k] for k in ("entrance_id", "clock_in", "clock_out", "status", "source", "manual_reason")}


def manual_entry(employee_id: str, day: str, clock_in: str, clock_out: str | None,
                 entrance: str, reason: str, admin_id: int) -> dict:
    """Add a record or edit an existing one for that employee and day.
    clock_in / clock_out are "HH:MM" office-local times on `day` ("YYYY-MM-DD").
    The first original value is kept in original_value; the audit entry is written
    in the same transaction, so neither is saved without the other."""
    fields = {}
    reason = " ".join((reason or "").split())
    if len(reason) < 3:
        fields["reason"] = "A reason is required (for example: forgot to check out, confirmed by manager)."
    try:
        d = date.fromisoformat((day or "").strip())
        if d > timeutil.today():
            fields["date"] = "The date cannot be in the future."
    except ValueError:
        d = None
        fields["date"] = "Enter a valid date."
    try:
        ent = resolve_entrance(entrance)
    except AttendanceError as e:
        ent = None
        fields.update(e.fields)
    cin = cout = None
    if d is not None:
        try:
            cin = timeutil.combine(d, clock_in or "")
        except ValueError:
            fields["clock_in"] = "Enter the clock-in time as HH:MM."
        if clock_out not in (None, ""):
            try:
                cout = timeutil.combine(d, clock_out)
            except ValueError:
                fields["clock_out"] = "Enter the clock-out time as HH:MM."
        now = timeutil.now()
        if cin and cin > now:
            fields["clock_in"] = "The clock-in time cannot be in the future."
        if cout and cout > now:
            fields["clock_out"] = "The clock-out time cannot be in the future."
        if cin and cout and cout <= cin:
            fields["clock_out"] = "Clock-out must be later than clock-in."
    if fields:
        raise AttendanceError("Please fix the highlighted fields.", fields=fields)

    emp_id = (employee_id or "").strip().upper()
    new = {"entrance_id": ent, "clock_in": timeutil.iso(cin),
           "clock_out": timeutil.iso(cout) if cout else None}
    with get_db() as conn:
        emp = _employee(conn, emp_id)
        now_s = timeutil.iso(timeutil.now())
        row = conn.execute("SELECT * FROM attendance WHERE employee_id = ? AND date = ?",
                           (emp_id, d.isoformat())).fetchone()
        if row is None:
            record_id = conn.execute(
                "INSERT INTO attendance (employee_id, date, entrance_id, clock_in, clock_out, status, "
                "source, manual_reason, entered_by, entered_at) "
                "VALUES (?, ?, ?, ?, ?, 'Manually entered', 'manual', ?, ?, ?) RETURNING id",
                (emp_id, d.isoformat(), ent, new["clock_in"], new["clock_out"], reason, admin_id, now_s),
            ).fetchone()[0]
            before = None
        else:
            record_id, before = row["id"], _snapshot(row)
            original = row["original_value"] or json.dumps(before)  # keep the first original
            conn.execute(
                "UPDATE attendance SET entrance_id = ?, clock_in = ?, clock_out = ?, "
                "status = 'Manually entered', manual_reason = ?, original_value = ?, "
                "entered_by = ?, entered_at = ? WHERE id = ?",
                (ent, new["clock_in"], new["clock_out"], reason, original, admin_id, now_s, record_id),
            )

        def short(v):
            if not v:
                return "none"
            return f"in {v['clock_in'][11:16]}, out {(v['clock_out'] or '')[11:16] or 'none'}, {v['entrance_id']}"
        audit_service.log_action(
            "manual_entry", actor_admin_id=admin_id,
            target=f"{emp_id} {d.isoformat()} (record {record_id})",
            reason=f"{reason} [before: {short(before)}; after: {short(new)}]",
            conn=conn,
        )
        row = conn.execute("SELECT * FROM attendance WHERE id = ?", (record_id,)).fetchone()
        # Hybrid split: mirror the entry to the office live store (times and status only)
        sync_cloud.queue_command(conn, "manual_entry", employee_id=emp_id, date=row["date"],
                                 entrance=row["entrance_id"], clock_in=row["clock_in"],
                                 clock_out=row["clock_out"], status=row["status"])
    return _admin_row(row, emp)


# ── Admin: history, filters, export (FR11, FR12) ─────────────────────────────

def _admin_row(row, emp) -> dict:
    s = _summary(row, emp)
    s.pop("expected_clock_out")  # admin history shows recorded values only
    s.update({
        "id": row["id"], "source": row["source"], "manual_reason": row["manual_reason"],
        "original_value": json.loads(row["original_value"]) if row["original_value"] else None,
        "is_demo": bool(row["is_demo"]),
    })
    return s


def list_attendance(employee_id: str | None = None, department: str | None = None,
                    date_from: str | None = None, date_to: str | None = None,
                    status: str | None = None, entrance: str | None = None,
                    limit: int = 1000, offset: int = 0) -> dict:
    """Filtered history with employee name and department joined from employees."""
    where, params = ["1 = 1"], []
    if employee_id:
        where.append("a.employee_id = ?")
        params.append(employee_id.strip().upper())
    if department:
        where.append("e.department = ?")
        params.append(department)
    for value, op in ((date_from, ">="), (date_to, "<=")):
        if value:
            try:
                date.fromisoformat(value)
            except ValueError:
                raise AttendanceError("Dates must be YYYY-MM-DD.", fields={"date": "Enter a valid date."})
            where.append(f"a.date {op} ?")
            params.append(value)
    if status:
        if status not in FILTER_STATUSES:
            raise AttendanceError("Unknown status filter.", fields={"status": "Choose a status from the list."})
        if status == CHECKED_IN_LABEL:
            where.append("a.status IS NULL")
        else:
            where.append("a.status = ?")
            params.append(status)
    if entrance:
        where.append("a.entrance_id = ?")
        params.append(resolve_entrance(entrance))

    sql_from = ("FROM attendance a JOIN employees e ON e.employee_id = a.employee_id "
                "WHERE " + " AND ".join(where))
    with get_db() as conn:
        mark_missing_out(conn)
        total = conn.execute(f"SELECT COUNT(*) {sql_from}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT a.*, e.full_name, e.department {sql_from} "
            "ORDER BY a.date DESC, a.clock_in DESC LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
    return {"total": total, "rows": [_admin_row(r, r) for r in rows]}


EXPORT_COLUMNS = ["Employee ID", "Employee name", "Department", "Date", "Entrance",
                  "Clock-in", "Clock-out", "Duration", "Duration (minutes)", "Status",
                  "Source", "Manual entry reason"]


def export_xlsx(**filters) -> bytes:
    """Real .xlsx of the filtered history, including department (FR12)."""
    data = list_attendance(limit=1_000_000, **filters)
    wb = Workbook()
    ws = wb.active
    ws.title = "Attendance"
    ws.append(EXPORT_COLUMNS)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="111111")
    for r in data["rows"]:
        cin = timeutil.parse(r["clock_in"]).replace(tzinfo=None)
        cout = timeutil.parse(r["clock_out"]).replace(tzinfo=None) if r["clock_out"] else None
        ws.append([r["employee_id"], r["full_name"], r["department"], date.fromisoformat(r["date"]),
                   r["entrance"], cin, cout, r["duration"], r["duration_minutes"], r["status"],
                   r["source"], r["manual_reason"]])
    for row in ws.iter_rows(min_row=2):
        row[3].number_format = "yyyy-mm-dd"
        row[5].number_format = "hh:mm"
        row[6].number_format = "hh:mm"
    widths = [12, 24, 18, 12, 14, 10, 10, 10, 10, 18, 9, 40]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    info = wb.create_sheet("About")
    info.append(["FaceTrack attendance export"])
    info.append(["Exported at", timeutil.iso(timeutil.now())])
    info.append(["Times are local to", settings.timezone])
    info.append(["Rows", data["total"]])
    info.append(["Filters", json.dumps({k: v for k, v in filters.items() if v})])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
