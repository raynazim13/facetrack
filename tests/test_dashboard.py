# tests/test_dashboard.py
# Task 8: every dashboard calculation on known data with a frozen clock.
#
# Frozen "now": Friday 13 Nov 2026, 10:00 Kuala Lumpur. Default range: 15 Oct to 13 Nov.
# Records (clock-in, clock-out):
#   A Engineering 10 Nov 09:00:00 18:00:00   on time (exactly at the cutoff), 9h 00m
#   A Engineering 11 Nov 09:00:01 18:30:01   late (one second after),        9h 30m
#   B Engineering 10 Nov 08:30:00 17:00:00   on time,                        8h 30m
#   B Engineering 11 Nov 09:30:00 none       late, Missing out
#   C Finance     12 Nov 08:00:00 16:00:00   on time, Manually entered,      8h 00m
#   C Finance     13 Nov 08:15:00 none       today, still checked in
#   A Engineering  1 Oct 07:00:00 16:00:00   outside the default 30-day range
#   D Operations  no records
import io
import json
from datetime import datetime, time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from conftest import login_as

from app.core import timeutil
from app.core.database import get_db
from app.services import auth_service, dashboard_service as dash
from app.services.attendance_service import AttendanceError
from app.services.settings_service import update_setting

KL = timeutil.TZ


@pytest.fixture
def clock(monkeypatch):
    c = SimpleNamespace(t=datetime(2026, 11, 13, 10, 0, tzinfo=KL))
    monkeypatch.setattr(timeutil, "now", lambda: c.t)
    return c


@pytest.fixture
def data(clock):
    with get_db() as conn:
        for emp, name, dept in (("A", "Alice Example", "Engineering"), ("B", "Bob Example", "Engineering"),
                                ("C", "Cara Example", "Finance"), ("D", "Dan Example", "Operations")):
            conn.execute("INSERT INTO employees (employee_id, full_name, department, created_at) "
                         "VALUES (?, ?, ?, '2026-01-01T00:00:00+08:00')", (emp, name, dept))

        def add(emp, day, cin, cout=None, status=None, source="face", reason=None):
            conn.execute(
                "INSERT INTO attendance (employee_id, date, entrance_id, clock_in, clock_out, status, source, manual_reason) "
                "VALUES (?, ?, 'Welcome Door', ?, ?, ?, ?, ?)",
                (emp, day, f"{day}T{cin}+08:00", f"{day}T{cout}+08:00" if cout else None, status, source, reason))
        add("A", "2026-11-10", "09:00:00", "18:00:00", "Complete")
        add("A", "2026-11-11", "09:00:01", "18:30:01", "Complete")
        add("B", "2026-11-10", "08:30:00", "17:00:00", "Complete")
        add("B", "2026-11-11", "09:30:00")                       # becomes Missing out
        add("C", "2026-11-12", "08:00:00", "16:00:00", "Manually entered", "manual", "Front desk check-in")
        add("C", "2026-11-13", "08:15:00")                       # today, open
        add("A", "2026-10-01", "07:00:00", "16:00:00", "Complete")


# Calculations ------------------------------------------------------------------

def test_default_range_is_last_30_days(data):
    s = dash.summary()
    assert s["filters"] == {"department": None, "date_from": "2026-10-15", "date_to": "2026-11-13"}
    assert s["days"] == 30 and s["overall"]["records"] == 6  # the 1 Oct record is outside


def test_average_clock_in_overall(data):
    o = dash.summary()["overall"]
    # (540 + 540.0167 + 510 + 570 + 480 + 495) / 6 = 522.50 minutes = 08:42:30, shown rounded as 08:43
    assert o["avg_clock_in_minutes"] == pytest.approx(522.5, abs=0.05)
    assert o["avg_clock_in"] == "08:43"


def test_average_clock_in_by_department(data):
    by = {d["department"]: d for d in dash.summary()["by_department"]}
    assert set(by) == {"Engineering", "Finance"}               # Operations has no records
    assert by["Engineering"]["avg_clock_in"] == "09:00" and by["Engineering"]["records"] == 4
    assert by["Finance"]["avg_clock_in"] == "08:08"            # (480 + 495) / 2 = 487.5 minutes
    assert by["Engineering"]["late"] == 2 and by["Engineering"]["late_share"] == 50.0
    assert by["Finance"]["late"] == 0 and by["Finance"]["avg_duration"] == "8h 00m"
    assert by["Engineering"]["avg_duration"] == "9h 00m"       # (540 + 570 + 510) / 3
    assert by["Engineering"]["missing_out"] == 1


def test_clock_ins_by_hour(data):
    hist = dash.summary()["clock_ins_by_hour"]
    assert [(h["label"], h["count"]) for h in hist] == [("07:00", 0), ("08:00", 3), ("09:00", 3), ("10:00", 0)]


def test_on_time_vs_late_cutoff_is_strictly_after(data):
    o = dash.summary()["overall"]
    # 09:00:00 is on time, 09:00:01 and 09:30 are late
    assert (o["on_time"], o["late"], o["late_share"]) == (4, 2, 33.3)
    assert dash.summary()["late_after"] == "09:00"


def test_late_cutoff_is_an_adjustable_setting(data):
    update_setting("late_after_minutes", 510)       # 08:30
    s = dash.summary()
    assert s["late_after"] == "08:30"
    assert (s["overall"]["late"], s["overall"]["late_share"]) == (3, 50.0)  # 08:30:00 itself is on time


def test_average_working_duration_uses_finished_records_only(data):
    o = dash.summary()["overall"]
    # (540 + 570 + 510 + 480) / 4 = 525 minutes; the open and Missing out records have no duration
    assert (o["avg_duration_minutes"], o["avg_duration"], o["finished_records"]) == (525.0, "8h 45m", 4)


def test_missing_out_count(data):
    assert dash.summary()["overall"]["missing_out"] == 1


def test_today_counts(data, clock):
    t = dash.summary()["today"]
    assert t == {"date": "2026-11-13", "checked_in_now": 1, "checked_out": 0, "not_checked_in": 3, "employees": 4}
    # today's figures follow the department filter but not the date range
    t2 = dash.summary(department="Finance", date_from="2026-10-01", date_to="2026-10-31")["today"]
    assert (t2["checked_in_now"], t2["employees"], t2["not_checked_in"]) == (1, 1, 0)


def test_department_filter(data):
    s = dash.summary(department="Engineering")
    assert s["overall"]["records"] == 4 and [d["department"] for d in s["by_department"]] == ["Engineering"]
    assert s["today"] == {"date": "2026-11-13", "checked_in_now": 0, "checked_out": 0, "not_checked_in": 2, "employees": 2}


def test_date_range_filter(data):
    s = dash.summary(date_from="2026-10-01", date_to="2026-11-13")
    assert s["overall"]["records"] == 7 and s["days"] == 44
    assert s["clock_ins_by_hour"][0]["label"] == "06:00"         # axis widens for the 07:00 record
    assert dash.summary(date_from="2026-11-12", date_to="2026-11-12")["overall"]["records"] == 1


def test_empty_period(data):
    s = dash.summary(date_from="2026-09-01", date_to="2026-09-05")
    assert s["overall"]["records"] == 0 and s["overall"]["avg_clock_in"] is None
    assert s["overall"]["late_share"] is None and s["by_department"] == []
    assert [h["label"] for h in s["clock_ins_by_hour"]] == ["07:00", "08:00", "09:00", "10:00"]


def test_invalid_filters(data):
    for kwargs in ({"department": "Sales"}, {"date_from": "13/11/2026"},
                   {"date_from": "2026-11-13", "date_to": "2026-11-01"}):
        with pytest.raises(AttendanceError):
            dash.summary(**kwargs)


def test_sample_data_flag(data):
    assert dash.summary()["includes_sample_data"] is False
    with get_db() as conn:
        conn.execute("UPDATE attendance SET is_demo = 1 WHERE employee_id = 'A' AND date = '2026-11-10'")
    assert dash.summary()["includes_sample_data"] is True
    assert dash.summary(department="Finance")["includes_sample_data"] is False


def test_aggregates_only_no_people_and_no_live_timer(data):
    text = json.dumps(dash.summary())
    for name in ("Alice", "Bob", "Cara", "Dan", "employee_id", "full_name"):
        assert name not in text, name
    for word in ("elapsed", "remaining", "so_far"):
        assert word not in text


def test_times_are_kuala_lumpur(data):
    # 01:00 UTC on 10 Nov is 09:00 in Kuala Lumpur: stored with the offset and read back as 09:00
    with get_db() as conn:
        conn.execute("UPDATE attendance SET clock_in = '2026-11-10T01:00:00+00:00' WHERE employee_id = 'A' AND date = '2026-11-10'")
    by = {d["department"]: d for d in dash.summary()["by_department"]}
    assert by["Engineering"]["avg_clock_in"] == "09:00"


# Power BI export -----------------------------------------------------------------

def _sheet(content):
    wb = load_workbook(io.BytesIO(content))
    return wb, list(wb["Attendance"].iter_rows(values_only=True))


def test_power_bi_export_columns_and_types(data):
    wb, rows = _sheet(dash.export_power_bi())
    assert list(rows[0]) == ["Date", "Employee ID", "Department", "Entrance", "Clock in", "Clock out",
                             "Hour of day", "Duration (hours)", "Status", "Late flag"]
    body = [dict(zip(rows[0], r)) for r in rows[1:]]
    assert len(body) == 6
    assert body[0]["Clock in"] == time(8, 30)    # sorted by date, then clock-in
    first = [r for r in body if r["Employee ID"] == "A" and r["Date"] == datetime(2026, 11, 10)][0]
    assert first["Clock in"] == time(9, 0)
    assert first["Clock out"] == time(18, 0) and first["Hour of day"] == 9
    assert first["Duration (hours)"] == 9.0 and first["Late flag"] is False and first["Status"] == "Complete"
    late = [r for r in body if r["Employee ID"] == "A" and r["Date"] == datetime(2026, 11, 11)][0]
    assert late["Late flag"] is True and late["Duration (hours)"] == 9.5
    statuses = {r["Status"] for r in body}
    assert statuses == {"Complete", "Missing out", "Manually entered", "Checked in"}
    open_row = [r for r in body if r["Status"] == "Checked in"][0]
    assert open_row["Clock out"] is None and open_row["Duration (hours)"] is None
    assert "FaceTrackAttendance" in wb["Attendance"].tables      # named table for Power BI
    about = {r[0]: r[1] for r in wb["About"].iter_rows(values_only=True)}
    assert about["Times are local to"] == "Asia/Kuala_Lumpur" and about["Includes sample data"] == "No"


def test_power_bi_export_uses_filters_and_cutoff(data):
    _, rows = _sheet(dash.export_power_bi(department="Finance"))
    assert {r[2] for r in rows[1:]} == {"Finance"} and len(rows) == 3
    update_setting("late_after_minutes", 450)   # 07:30: every clock-in in range is late
    _, rows = _sheet(dash.export_power_bi())
    assert all(r[9] is True for r in rows[1:])


def test_power_bi_export_empty_period(data):
    wb, rows = _sheet(dash.export_power_bi(date_from="2026-09-01", date_to="2026-09-02"))
    assert len(rows) == 1 and not wb["Attendance"].tables


# API and access ------------------------------------------------------------------

@pytest.fixture
def client(data):
    import main
    with TestClient(main.app, base_url="https://testserver") as c:
        yield c


def test_dashboard_endpoints_need_admin(client):
    paths = ["/api/dashboard/summary", "/api/dashboard/export-powerbi.xlsx"]
    for p in paths:
        assert client.get(p).status_code == 401
    auth_service.create_user("staff", "staff-pass-1", role="employee")
    login_as(client, "staff", "staff-pass-1")
    for p in paths:
        assert client.get(p).status_code == 403
    client.post("/api/auth/logout")
    login_as(client)
    r = client.get("/api/dashboard/summary", params={"department": "Engineering"})
    assert r.status_code == 200 and r.json()["overall"]["records"] == 4
    x = client.get("/api/dashboard/export-powerbi.xlsx", params={"department": "Finance"})
    assert x.status_code == 200 and "spreadsheetml" in x.headers["content-type"]
    assert "attachment" in x.headers["content-disposition"]


def test_dashboard_api_bad_filter(client):
    login_as(client)
    r = client.get("/api/dashboard/summary", params={"department": "Sales"})
    assert r.status_code == 422 and "department" in r.json()["fields"]


def test_late_cutoff_via_settings_api(client):
    login_as(client)
    assert client.put("/api/settings/late_after_minutes", json={"value": 555}).status_code == 200
    assert client.get("/api/dashboard/summary").json()["late_after"] == "09:15"
    assert client.put("/api/settings/late_after_minutes", json={"value": 2000}).status_code == 422
