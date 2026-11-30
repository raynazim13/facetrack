# tests/test_attendance.py
# Task 4: clock-in, clock-out, tokens, statuses, manual entries, filters, Excel export.
# The clock is frozen and moved by hand, so every time-based rule is tested exactly.
import io
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from conftest import login_as
from openpyxl import load_workbook

from app.core import timeutil
from app.core.database import get_db
from app.services import attendance_service as att
from app.services import audit_service
from app.services.attendance_service import AttendanceError

KL = timeutil.TZ


class Clock:
    def __init__(self, t):
        self.t = t

    def advance(self, **kw):
        self.t += timedelta(**kw)


@pytest.fixture
def clock(monkeypatch):
    c = Clock(datetime(2026, 11, 13, 9, 0, 0, tzinfo=KL))  # Friday 09:00 in Kuala Lumpur
    monkeypatch.setattr(timeutil, "now", lambda: c.t)
    att._tokens.clear()
    return c


@pytest.fixture
def client(clock):
    import main
    with TestClient(main.app, base_url="https://testserver") as c:
        login_as(c)  # admin routes need an admin session (task 5)
        yield c


def add_emp(emp_id="E1", name="Maya Calloway", dept="Engineering"):
    with get_db() as conn:
        conn.execute("INSERT INTO employees (employee_id, full_name, department, created_at) "
                     "VALUES (?, ?, ?, '2026-01-01T00:00:00+08:00')", (emp_id, name, dept))


def records(emp_id="E1"):
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM attendance WHERE employee_id = ? ORDER BY date", (emp_id,))]


def count(table):
    with get_db() as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def insert_record(emp_id, day, cin, cout=None, status=None, source="face", entrance="Welcome Door", reason=None):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO attendance (employee_id, date, entrance_id, clock_in, clock_out, status, source, manual_reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (emp_id, day, entrance, f"{day}T{cin}:00+08:00", f"{day}T{cout}:00+08:00" if cout else None,
             status, source, reason))


# Time zone ------------------------------------------------------------------

def test_real_clock_is_kuala_lumpur_time(monkeypatch):
    monkeypatch.undo()
    n = timeutil.now()
    assert n.utcoffset() == timedelta(hours=8) and n.microsecond == 0
    assert timeutil.iso(n).endswith("+08:00")


def test_record_uses_kuala_lumpur_calendar_day(clock):
    add_emp()
    # 23:30 UTC on 13 Nov is 07:30 on 14 Nov in Kuala Lumpur
    clock.t = datetime(2026, 11, 13, 23, 30, tzinfo=timezone.utc).astimezone(KL)
    r = att.record_identified_scan("E1", "welcome")
    assert r["date"] == "2026-11-14"
    assert r["clock_in"] == "2026-11-14T07:30:00+08:00"
    assert r["expected_clock_out"] == "2026-11-14T16:30:00+08:00"  # clock-in + 9 h


def test_naive_values_read_as_local_time():
    assert timeutil.iso(timeutil.parse("2026-11-13T09:00:00")) == "2026-11-13T09:00:00+08:00"


# Kiosk flow ------------------------------------------------------------------

def test_first_scan_checks_in(clock):
    add_emp()
    r = att.record_identified_scan("E1", "second", score=0.81)
    assert r["state"] == "checked_in"
    assert r["full_name"] == "Maya Calloway" and r["department"] == "Engineering"
    assert r["entrance"] == "Second Door" and r["door_unlocked"] is True
    assert r["clock_in"] == "2026-11-13T09:00:00+08:00"
    assert r["expected_clock_out"] == "2026-11-13T18:00:00+08:00"
    assert r["status"] == "Checked in" and "scan_token" not in r
    [rec] = records()
    assert rec["status"] is None and rec["source"] == "face"   # "Checked in" is never stored
    with get_db() as conn:
        scan = conn.execute("SELECT * FROM scan_log").fetchone()
        door = conn.execute("SELECT * FROM door_events").fetchone()
    assert scan["result"] == "identified" and scan["score"] == 0.81
    assert door["entrance_id"] == "Second Door" and door["employee_id"] == "E1"


def test_guide_offered_only_once(clock):
    add_emp()
    assert att.record_identified_scan("E1", "welcome")["offer_guide"] is True
    clock.advance(days=1)
    assert att.record_identified_scan("E1", "welcome")["offer_guide"] is False


def test_second_scan_is_already_checked_in(clock):
    add_emp()
    att.record_identified_scan("E1", "welcome")
    clock.advance(hours=2, minutes=14, seconds=36)
    r = att.record_identified_scan("E1", "second")
    assert r["state"] == "already_checked_in"
    assert r["entrance"] == "Welcome Door"           # the record keeps the check-in entrance
    assert r["working_duration_so_far"] == "2h 14m"
    assert r["scan_token"] and r["token_expires_in"] == 60
    assert len(records()) == 1                        # no duplicate record (FR8)


def scan_then_token(clock):
    att.record_identified_scan("E1", "welcome")
    clock.advance(hours=9, minutes=5)
    return att.record_identified_scan("E1", "welcome")["scan_token"]


def test_checkout_with_token(clock):
    add_emp()
    token = scan_then_token(clock)
    clock.advance(seconds=10)
    r = att.checkout("E1", token)
    assert r["state"] == "checked_out" and r["status"] == "Complete"
    assert r["clock_out"] == "2026-11-13T18:05:10+08:00"
    assert r["duration"] == "9h 05m" and r["duration_minutes"] == 545
    assert records()[0]["status"] == "Complete"


def test_token_is_single_use(clock):
    add_emp()
    token = scan_then_token(clock)
    att.checkout("E1", token)
    with pytest.raises(AttendanceError) as e:
        att.checkout("E1", token)
    assert e.value.status == 403 and e.value.code == "invalid_token"


def test_token_valid_until_60_seconds(clock):
    add_emp()
    token = scan_then_token(clock)
    clock.advance(seconds=59)
    assert att.checkout("E1", token)["state"] == "checked_out"


def test_token_expires_after_60_seconds(clock):
    add_emp()
    token = scan_then_token(clock)
    clock.advance(seconds=60)
    with pytest.raises(AttendanceError) as e:
        att.checkout("E1", token)
    assert e.value.code == "expired_token"
    assert records()[0]["clock_out"] is None
    # and the expired token is gone, not reusable
    with pytest.raises(AttendanceError) as e:
        att.checkout("E1", token)
    assert e.value.code == "invalid_token"


def test_checkout_requires_token_for_same_employee(clock):
    add_emp()
    add_emp("E2", "Nik", "Finance")
    token = scan_then_token(clock)
    for emp, tok in (("E1", ""), ("E1", "made-up"), ("E2", token)):
        with pytest.raises(AttendanceError) as e:
            att.checkout(emp, tok)
        assert e.value.status == 403
    assert records()[0]["clock_out"] is None


def test_scan_after_clock_out_returns_summary_and_creates_nothing(clock):
    add_emp()
    att.checkout("E1", scan_then_token(clock))
    before = (count("attendance"), records())
    clock.advance(minutes=30)
    r = att.record_identified_scan("E1", "second")
    assert r["state"] == "already_checked_out"
    assert r["clock_in"] == "2026-11-13T09:00:00+08:00" and r["duration"] == "9h 05m"
    assert "scan_token" not in r
    assert (count("attendance"), records()) == before


def test_next_day_scan_creates_new_record(clock):
    add_emp()
    att.record_identified_scan("E1", "welcome")
    clock.advance(days=1)
    assert att.record_identified_scan("E1", "welcome")["state"] == "checked_in"
    assert [r["date"] for r in records()] == ["2026-11-13", "2026-11-14"]


def test_spoof_scan_logged_and_audited(clock):
    att.log_scan("spoof_detected", "Welcome Door", score=0.12)
    with get_db() as conn:
        assert conn.execute("SELECT result FROM scan_log").fetchone()[0] == "spoof_detected"
    assert audit_service.list_audit()[0]["action"] == "spoof_attempt"
    assert count("attendance") == 0 and count("door_events") == 0


def test_unknown_entrance_rejected(clock):
    add_emp()
    with pytest.raises(AttendanceError):
        att.record_identified_scan("E1", "back")


# Missing out -----------------------------------------------------------------

def test_missing_out_for_past_days(clock):
    add_emp()
    insert_record("E1", "2026-11-12", "09:02")                       # yesterday, no clock-out
    insert_record("E1", "2026-11-11", "09:00", "18:00", "Complete")
    insert_record("E1", "2026-11-10", "09:00", None, "Manually entered", "manual", reason="front desk")
    att.record_identified_scan("E1", "welcome")                      # today, open
    assert att.mark_missing_out() == 0  # already applied by the scan above
    statuses = {r["date"]: r["status"] for r in records()}
    assert statuses == {"2026-11-10": "Manually entered", "2026-11-11": "Complete",
                        "2026-11-12": "Missing out", "2026-11-13": None}
    shown = {r["date"]: r["status"] for r in att.list_attendance()["rows"]}
    assert shown["2026-11-13"] == "Checked in" and shown["2026-11-12"] == "Missing out"


def test_open_record_becomes_missing_out_next_day(clock):
    add_emp()
    att.record_identified_scan("E1", "welcome")
    clock.advance(days=1)
    rows = att.list_attendance()["rows"]
    assert rows[0]["status"] == "Missing out" and records()[0]["status"] == "Missing out"


def test_missing_out_applied_at_startup(clock):
    add_emp()
    insert_record("E1", "2026-11-12", "09:02")
    import main
    with TestClient(main.app, base_url="https://testserver"):
        pass
    assert records()[0]["status"] == "Missing out"


# Manual entry ----------------------------------------------------------------

def manual(client, **kw):
    body = {"employee_id": "E1", "date": "2026-11-12", "clock_in": "09:15",
            "clock_out": "18:20", "entrance": "Welcome Door", "reason": "Forgot to check out"}
    body.update(kw)
    return client.post("/api/attendance/manual", json=body)


def test_manual_entry_new_record(client):
    add_emp()
    r = manual(client)
    assert r.status_code == 200, r.json()
    body = r.json()
    assert body["status"] == "Manually entered" and body["source"] == "manual"
    assert body["duration"] == "9h 05m" and body["department"] == "Engineering"
    rec = records()[0]
    assert rec["clock_in"] == "2026-11-12T09:15:00+08:00" and rec["entered_by"] == 1
    assert rec["original_value"] is None
    entry = audit_service.list_audit()[0]
    assert entry["action"] == "manual_entry" and "Forgot to check out" in entry["reason"]
    assert entry["target"].startswith("E1 2026-11-12")


@pytest.mark.parametrize("reason", ["", "   ", "x"])
def test_manual_entry_requires_reason(client, reason):
    add_emp()
    r = manual(client, reason=reason)
    assert r.status_code == 422 and "reason" in r.json()["fields"]
    assert count("attendance") == 0 and audit_service.list_audit(action="manual_entry") == []


@pytest.mark.parametrize("kw,field", [
    ({"clock_out": "09:00"}, "clock_out"),              # not later than clock-in
    ({"date": "2026-11-14"}, "date"),                   # future day
    ({"date": "2026-11-13", "clock_in": "10:00", "clock_out": None}, "clock_in"),  # later today
    ({"clock_in": "9am"}, "clock_in"),
    ({"entrance": "Back Door"}, "entrance"),
])
def test_manual_entry_validation(client, kw, field):
    add_emp()
    r = manual(client, **kw)
    assert r.status_code == 422 and field in r.json()["fields"]


def test_manual_entry_unknown_employee(client):
    assert manual(client, employee_id="NOPE").status_code == 404


def test_manual_edit_keeps_first_original_value(client, clock):
    add_emp()
    att.record_identified_scan("E1", "second")          # face clock-in 09:00 today, no clock-out
    clock.advance(hours=10)
    login_as(client)  # the 09:00 session expired at 17:00
    r = manual(client, date="2026-11-13", clock_in="09:00", clock_out="18:00", entrance="Second Door",
               reason="Forgot to check out, confirmed by manager")
    assert r.status_code == 200
    rec = records()[0]
    assert rec["status"] == "Manually entered" and rec["source"] == "face"
    original = json.loads(rec["original_value"])
    assert original["clock_out"] is None and original["status"] is None and original["source"] == "face"

    manual(client, date="2026-11-13", clock_in="09:00", clock_out="18:30", entrance="Second Door",
           reason="Corrected clock-out time")
    rec2 = records()[0]
    assert json.loads(rec2["original_value"]) == original  # first original kept
    assert rec2["clock_out"] == "2026-11-13T18:30:00+08:00"
    reasons = [a["reason"] for a in audit_service.list_audit(action="manual_entry")]
    assert "before: in 09:00, out 18:00" in reasons[0] and "after: in 09:00, out 18:30" in reasons[0]


def test_manual_entry_rolls_back_if_audit_fails(client, monkeypatch):
    add_emp()
    def broken(*a, **kw):
        raise RuntimeError("audit unavailable")
    monkeypatch.setattr(att.audit_service, "log_action", broken)
    with pytest.raises(RuntimeError):
        att.manual_entry("E1", "2026-11-12", "09:00", "18:00", "Welcome Door", "Forgot", admin_id=1)
    assert count("attendance") == 0


def test_manual_open_record_checkout_keeps_status(clock):
    add_emp()
    att.manual_entry("E1", "2026-11-13", "08:30", None, "Welcome Door", "Badge reader down", admin_id=1)
    clock.advance(hours=9)
    token = att.record_identified_scan("E1", "welcome")["scan_token"]
    clock.advance(seconds=5)
    assert att.checkout("E1", token)["status"] == "Manually entered"


# History filters -------------------------------------------------------------

@pytest.fixture
def history(client):
    add_emp("E1", "Maya Calloway", "Engineering")
    add_emp("E2", "Nik", "Finance")
    insert_record("E1", "2026-11-10", "09:00", "18:00", "Complete")
    insert_record("E2", "2026-11-10", "09:08", "18:10", "Complete", entrance="Second Door")
    insert_record("E1", "2026-11-11", "09:02")  # becomes Missing out
    insert_record("E2", "2026-11-12", "09:15", "18:20", "Manually entered", "manual", reason="front desk")
    insert_record("E1", "2026-11-13", "08:55")  # today, open
    return client


@pytest.mark.parametrize("params,expected", [
    ({}, 5),
    ({"employee_id": "e2"}, 2),
    ({"department": "Engineering"}, 3),
    ({"date_from": "2026-11-11", "date_to": "2026-11-12"}, 2),
    ({"status": "Complete"}, 2),
    ({"status": "Missing out"}, 1),
    ({"status": "Manually entered"}, 1),
    ({"status": "Checked in"}, 1),
    ({"entrance": "second"}, 1),
    ({"entrance": "Welcome Door", "department": "Finance"}, 1),
])
def test_history_filters(history, params, expected):
    r = history.get("/api/attendance", params=params)
    assert r.status_code == 200 and r.json()["total"] == expected


def test_history_rows_have_department_and_no_live_timer(history):
    rows = history.get("/api/attendance").json()["rows"]
    assert rows[0]["date"] == "2026-11-13"  # newest first
    for row in rows:
        assert {"employee_id", "full_name", "department", "entrance", "clock_in",
                "clock_out", "duration", "status"} <= set(row)
        assert not any(w in k for k in row for w in ("so_far", "remaining", "elapsed", "expected"))
    open_row = rows[0]
    assert open_row["status"] == "Checked in" and open_row["duration"] is None


def test_history_bad_filter(history):
    assert history.get("/api/attendance", params={"status": "Late"}).status_code == 422
    assert history.get("/api/attendance", params={"date_from": "13/11/2026"}).status_code == 422


# Excel export ----------------------------------------------------------------

def test_excel_export(history):
    r = history.get("/api/attendance/export.xlsx", params={"department": "Finance"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "attachment" in r.headers["content-disposition"] and ".xlsx" in r.headers["content-disposition"]
    wb = load_workbook(io.BytesIO(r.content))
    ws = wb["Attendance"]
    rows = list(ws.iter_rows(values_only=True))
    header = rows[0]
    assert header == tuple(att.EXPORT_COLUMNS) and "Department" in header
    data = rows[1:]
    assert len(data) == 2 and {row[header.index("Department")] for row in data} == {"Finance"}
    first = dict(zip(header, data[0]))
    assert first["Employee ID"] == "E2" and first["Date"] == datetime(2026, 11, 12)
    assert first["Clock-in"] == datetime(2026, 11, 12, 9, 15)  # local time, as shown in the portal
    assert first["Duration"] == "9h 05m" and first["Duration (minutes)"] == 545
    assert first["Status"] == "Manually entered" and first["Manual entry reason"] == "front desk"
    assert ws.cell(row=2, column=6).number_format == "hh:mm"
    assert wb["About"]["B3"].value == "Asia/Kuala_Lumpur"


def test_excel_export_all_rows(history):
    wb = load_workbook(io.BytesIO(history.get("/api/attendance/export.xlsx").content))
    rows = list(wb["Attendance"].iter_rows(values_only=True))[1:]
    assert len(rows) == 5
    statuses = {r[9] for r in rows}
    assert statuses == {"Complete", "Missing out", "Manually entered", "Checked in"}


# Audit endpoint --------------------------------------------------------------

def test_audit_endpoint_read_only(history):
    manual(history)
    r = history.get("/api/audit")
    assert r.status_code == 200 and r.json()["chain"]["ok"]
    assert r.json()["entries"][0]["action"] == "manual_entry"
    for method in ("put", "patch", "delete"):
        assert getattr(history, method)("/api/audit").status_code == 405
