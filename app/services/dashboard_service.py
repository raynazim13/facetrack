# app/services/dashboard_service.py
# FaceTrack admin dashboard (brief section 8). Aggregates only.
#
# Everything is calculated from the attendance table (joined to employees for the
# department), in office time (Asia/Kuala_Lumpur):
#   - average clock-in time, overall and by department (mean time of day)
#   - clock-ins by hour of day
#   - on-time vs late: late = clock-in strictly after the cutoff (setting
#     late_after_minutes, default 540 = 09:00); a clock-in at 09:00:00 is on time
#   - average working duration, over records that have a clock-out
#   - Missing out count for the period
#   - today: checked in now (open records), checked out today, not checked in yet
# There is no live timer (NFR11) and no per-person view (NFR10): only counts and
# averages are returned. The Power BI export is the one place with a row per
# record, because the brief asks for it.
import io
from collections import defaultdict
from datetime import date, timedelta

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

from app.core import timeutil
from app.core.config import DEPARTMENTS, settings
from app.core.database import get_db
from app.services.attendance_service import AttendanceError, CHECKED_IN_LABEL, mark_missing_out, resolve_entrance
from app.services.settings_service import get_many

DEFAULT_DAYS = 30


def late_cutoff_minutes() -> int:
    return int(get_many(["late_after_minutes"])["late_after_minutes"])


def _hhmm(minutes: float | None) -> str | None:
    if minutes is None:
        return None
    m = int(round(minutes))
    return f"{m // 60:02d}:{m % 60:02d}"


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def resolve_range(date_from: str | None, date_to: str | None) -> tuple[date, date]:
    """Default: the last 30 days up to and including today (office time)."""
    try:
        end = date.fromisoformat(date_to) if date_to else timeutil.today()
        start = date.fromisoformat(date_from) if date_from else end - timedelta(days=DEFAULT_DAYS - 1)
    except ValueError:
        raise AttendanceError("Dates must be YYYY-MM-DD.", fields={"date": "Enter a valid date."})
    if start > end:
        raise AttendanceError("The start date must be on or before the end date.",
                              fields={"date_from": "Choose a start date before the end date."})
    return start, end


def _validate_department(department: str | None) -> None:
    if department and department not in DEPARTMENTS:
        raise AttendanceError("Unknown department.", fields={"department": "Choose a department from the list."})


def _records(conn, start: date, end: date, department: str | None, entrance: str | None = None) -> list[dict]:
    sql = ("SELECT a.*, e.department, e.is_demo AS employee_is_demo FROM attendance a "
           "JOIN employees e ON e.employee_id = a.employee_id WHERE a.date >= ? AND a.date <= ?")
    params: list = [start.isoformat(), end.isoformat()]
    if department:
        sql += " AND e.department = ?"
        params.append(department)
    if entrance:
        sql += " AND a.entrance_id = ?"
        params.append(resolve_entrance(entrance))
    rows = [dict(r) for r in conn.execute(sql + " ORDER BY a.date, a.clock_in", params).fetchall()]
    for r in rows:
        cin = timeutil.parse(r["clock_in"])
        r["_tod_seconds"] = cin.hour * 3600 + cin.minute * 60 + cin.second
        r["_hour"] = cin.hour
        cout = timeutil.parse(r["clock_out"]) if r["clock_out"] else None
        r["_minutes"] = timeutil.minutes_between(cin, cout) if cout else None
        r["_status"] = r["status"] or CHECKED_IN_LABEL
        r["_demo"] = bool(r["is_demo"] or r["employee_is_demo"])
    return rows


def _group_stats(rows: list[dict], cutoff_s: int) -> dict:
    tods = [r["_tod_seconds"] / 60 for r in rows]
    durations = [r["_minutes"] for r in rows if r["_minutes"] is not None]
    late = sum(1 for r in rows if r["_tod_seconds"] > cutoff_s)
    avg_dur = _mean(durations)
    return {
        "records": len(rows),
        "avg_clock_in_minutes": round(_mean(tods), 1) if tods else None,
        "avg_clock_in": _hhmm(_mean(tods)),
        "late": late,
        "on_time": len(rows) - late,
        "late_share": round(100 * late / len(rows), 1) if rows else None,
        "avg_duration_minutes": round(avg_dur, 1) if avg_dur is not None else None,
        "avg_duration": timeutil.format_duration(int(round(avg_dur))) if avg_dur is not None else None,
        "finished_records": len(durations),
        "missing_out": sum(1 for r in rows if r["status"] == "Missing out"),
    }


def summary(department: str | None = None, date_from: str | None = None, date_to: str | None = None) -> dict:
    _validate_department(department)
    start, end = resolve_range(date_from, date_to)
    cutoff = late_cutoff_minutes()
    today = timeutil.today()
    with get_db() as conn:
        mark_missing_out(conn)
        rows = _records(conn, start, end, department)
        today_rows = _records(conn, today, today, department)
        emp_sql = "SELECT employee_id, is_demo FROM employees WHERE deleted_at IS NULL"
        emp_params: list = []
        if department:
            emp_sql += " AND department = ?"
            emp_params.append(department)
        staff = [dict(r) for r in conn.execute(emp_sql, emp_params).fetchall()]

    overall = _group_stats(rows, cutoff * 60)

    by_dept = []
    grouped = defaultdict(list)
    for r in rows:
        grouped[r["department"]].append(r)
    for dept in DEPARTMENTS + sorted(set(grouped) - set(DEPARTMENTS)):
        if grouped.get(dept):
            by_dept.append({"department": dept, **_group_stats(grouped[dept], cutoff * 60)})

    # hour-of-day axis: the hours with data plus one empty hour each side (07:00 to 10:00 when empty)
    hours = [r["_hour"] for r in rows]
    lo, hi = (max(0, min(hours) - 1), min(23, max(hours) + 1)) if hours else (7, 10)
    hist = [{"hour": h, "label": f"{h:02d}:00", "count": hours.count(h)} for h in range(lo, hi + 1)]

    present_today = {r["employee_id"] for r in today_rows}
    today_block = {
        "date": today.isoformat(),
        "checked_in_now": sum(1 for r in today_rows if r["clock_out"] is None),
        "checked_out": sum(1 for r in today_rows if r["clock_out"] is not None),
        "not_checked_in": sum(1 for e in staff if e["employee_id"] not in present_today),
        "employees": len(staff),
    }

    return {
        "filters": {"department": department, "date_from": start.isoformat(), "date_to": end.isoformat()},
        "days": (end - start).days + 1,
        "late_after": _hhmm(cutoff),
        "late_after_minutes": cutoff,
        "overall": overall,
        "by_department": by_dept,
        "clock_ins_by_hour": hist,
        "today": today_block,
        "includes_sample_data": any(r["_demo"] for r in rows + today_rows) or any(e["is_demo"] for e in staff),
        "timezone": settings.timezone,
    }


POWER_BI_COLUMNS = ["Date", "Employee ID", "Department", "Entrance", "Clock in", "Clock out",
                    "Hour of day", "Duration (hours)", "Status", "Late flag"]


def export_power_bi(department: str | None = None, date_from: str | None = None,
                    date_to: str | None = None) -> bytes:
    """Flat .xlsx (one row per record, one Excel table) for connecting to Power BI."""
    _validate_department(department)
    start, end = resolve_range(date_from, date_to)
    cutoff_s = late_cutoff_minutes() * 60
    with get_db() as conn:
        mark_missing_out(conn)
        rows = _records(conn, start, end, department)

    wb = Workbook()
    ws = wb.active
    ws.title = "Attendance"
    ws.append(POWER_BI_COLUMNS)
    for r in rows:
        cin = timeutil.parse(r["clock_in"])
        cout = timeutil.parse(r["clock_out"]) if r["clock_out"] else None
        ws.append([
            date.fromisoformat(r["date"]), r["employee_id"], r["department"], r["entrance_id"],
            cin.time().replace(tzinfo=None), cout.time().replace(tzinfo=None) if cout else None,
            cin.hour, round(r["_minutes"] / 60, 2) if r["_minutes"] is not None else None,
            r["_status"], r["_tod_seconds"] > cutoff_s,
        ])
    for row in ws.iter_rows(min_row=2):
        row[0].number_format = "yyyy-mm-dd"
        row[4].number_format = "hh:mm"
        row[5].number_format = "hh:mm"
        row[7].number_format = "0.00"
    for i, width in enumerate([12, 13, 18, 14, 10, 10, 11, 15, 17, 10], start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="111111")
    ws.freeze_panes = "A2"
    if rows:  # a named Excel table lets Power BI pick the data up directly
        table = Table(displayName="FaceTrackAttendance", ref=f"A1:{get_column_letter(len(POWER_BI_COLUMNS))}{len(rows) + 1}")
        table.tableStyleInfo = TableStyleInfo(name="TableStyleLight1", showRowStripes=True)
        ws.add_table(table)

    info = wb.create_sheet("About")
    for line in (
        ["FaceTrack attendance export for Power BI"],
        ["Exported at", timeutil.iso(timeutil.now())],
        ["Times are local to", settings.timezone],
        ["Period", f"{start.isoformat()} to {end.isoformat()}"],
        ["Department", department or "All"],
        ["Late flag", f"TRUE when clock-in is after {_hhmm(cutoff_s / 60)}"],
        ["Duration (hours)", "Clock-out minus clock-in; empty while there is no clock-out"],
        ["Includes sample data", "Yes" if any(r["_demo"] for r in rows) else "No"],
        ["Rows", len(rows)],
        ["Purpose", "Attendance management only (not productivity or performance tracking)"],
    ):
        info.append(line)
    info.column_dimensions["A"].width = 22
    info.column_dimensions["B"].width = 70

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
