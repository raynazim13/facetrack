# tests/test_seed_demo.py
# Task 8: scripts/seed_demo.py, run against the temporary test database with a frozen clock.
import importlib.util
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from statistics import mean
from types import SimpleNamespace

import pytest

from app.core import timeutil
from app.core.database import get_db
from app.services import audit_service

SPEC = importlib.util.spec_from_file_location(
    "seed_demo", Path(__file__).resolve().parent.parent / "scripts" / "seed_demo.py")
seed_demo = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(seed_demo)


@pytest.fixture
def clock(monkeypatch):
    c = SimpleNamespace(t=datetime(2026, 11, 13, 10, 0, tzinfo=timeutil.TZ))  # Friday 10:00
    monkeypatch.setattr(timeutil, "now", lambda: c.t)
    return c


def rows(sql, params=()):
    with get_db() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def minutes_of_day(iso):
    t = timeutil.parse(iso)
    return t.hour * 60 + t.minute + t.second / 60


@pytest.fixture
def seeded(clock):
    return seed_demo.seed()


def test_thirty_fictional_employees_across_six_departments(seeded):
    emps = rows("SELECT * FROM employees")
    assert len(emps) == 30 and all(e["is_demo"] == 1 for e in emps)
    assert all(e["employee_id"].startswith("DEMO-") for e in emps)
    assert Counter(e["department"] for e in emps) == {d: 5 for d in seed_demo.DEPARTMENTS}
    assert all(e["face_status"] == "not_registered" for e in emps)
    assert rows("SELECT COUNT(*) AS n FROM face_templates")[0]["n"] == 0
    assert len({e["full_name"] for e in emps}) == 30


def test_sixty_weekdays_plus_today(seeded):
    days = sorted({date.fromisoformat(r["date"]) for r in rows("SELECT date FROM attendance")})
    past = [d for d in days if d < date(2026, 11, 13)]
    assert len(past) == 60 and all(d.weekday() < 5 for d in past)
    assert days[-1] == date(2026, 11, 13)
    assert all(r["is_demo"] == 1 for r in rows("SELECT is_demo FROM attendance"))


def test_plausible_clock_in_pattern(seeded):
    recs = rows("SELECT a.clock_in, e.department FROM attendance a JOIN employees e USING (employee_id)")
    tods = [minutes_of_day(r["clock_in"]) for r in recs]
    in_window = sum(8 * 60 + 15 <= t <= 9 * 60 + 15 for t in tods) / len(tods)
    late = sum(t > 9 * 60 for t in tods) / len(tods)
    assert in_window > 0.7 and 0.03 < late < 0.3
    by = {d: mean(minutes_of_day(r["clock_in"]) for r in recs if r["department"] == d) for d in seed_demo.DEPARTMENTS}
    assert by["Engineering"] > by["Operations"] + 20
    assert max(by, key=by.get) == "Engineering" and min(by, key=by.get) == "Operations"


def test_plausible_durations(seeded):
    recs = rows("SELECT clock_in, clock_out FROM attendance WHERE clock_out IS NOT NULL")
    hours = [(timeutil.parse(r["clock_out"]) - timeutil.parse(r["clock_in"])).total_seconds() / 3600 for r in recs]
    assert 8.6 < mean(hours) < 9.4
    assert any(h < 7 for h in hours) and any(h > 10 for h in hours)


def test_missing_out_manual_entries_and_audit(seeded):
    missing = rows("SELECT * FROM attendance WHERE status = 'Missing out'")
    manual = rows("SELECT * FROM attendance WHERE status = 'Manually entered'")
    assert 3 <= len(missing) <= 30 and 3 <= len(manual) <= 20
    assert all(m["manual_reason"] and m["entered_by"] == 1 and m["entered_at"] for m in manual)
    assert any(m["original_value"] for m in manual) and any(m["source"] == "manual" for m in manual)
    audit = audit_service.list_audit(action="manual_entry")
    assert len(audit) == len(manual) == seeded["manual"]
    assert all(a["reason"].startswith("[Sample data]") for a in audit)
    assert audit_service.verify_chain()["ok"]


def test_todays_open_check_ins(seeded, clock):
    today = rows("SELECT * FROM attendance WHERE date = '2026-11-13'")
    assert today and all(r["clock_out"] is None and r["status"] is None for r in today)
    assert all(timeutil.parse(r["clock_in"]) <= clock.t for r in today)
    assert seeded["open_today"] == len(today)


def test_idempotent(clock):
    first = seed_demo.seed()
    counts = [rows(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"] for t in ("employees", "attendance", "audit_log")]
    second = seed_demo.seed()
    assert first["attendance"] > 1500 and not any(second.values())
    assert counts == [rows(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"] for t in ("employees", "attendance", "audit_log")]


def test_same_data_every_run(clock):
    seed_demo.seed()
    before = rows("SELECT employee_id, date, clock_in, clock_out, status FROM attendance ORDER BY employee_id, date")
    seed_demo.clear()
    seed_demo.seed()
    after = rows("SELECT employee_id, date, clock_in, clock_out, status FROM attendance ORDER BY employee_id, date")
    assert before == after


def test_clear_removes_only_demo_rows(clock):
    with get_db() as conn:
        conn.execute("INSERT INTO employees (employee_id, full_name, department, created_at) "
                     "VALUES ('REAL-1', 'Real Person', 'Finance', '2026-01-01T00:00:00+08:00')")
        conn.execute("INSERT INTO attendance (employee_id, date, entrance_id, clock_in, clock_out, status, source) "
                     "VALUES ('REAL-1', '2026-11-12', 'Welcome Door', '2026-11-12T09:00:00+08:00', "
                     "'2026-11-12T18:00:00+08:00', 'Complete', 'face')")
        conn.execute("INSERT INTO scan_log (timestamp, entrance_id, result, employee_id) "
                     "VALUES ('2026-11-12T09:00:00+08:00', 'Welcome Door', 'identified', 'REAL-1')")
    audit_service.log_action("login", actor_admin_id=1, target="admin")
    seed_demo.seed()
    with get_db() as conn:  # a kiosk scan by a demo employee is removed too
        conn.execute("INSERT INTO scan_log (timestamp, entrance_id, result, employee_id) "
                     "VALUES ('2026-11-13T09:00:00+08:00', 'Welcome Door', 'identified', 'DEMO-001')")
    audit_before = len(audit_service.list_audit(limit=1000))

    removed = seed_demo.clear()
    assert removed["employees"] == 30 and removed["attendance"] > 1500 and removed["scan_log"] == 1
    assert [r["employee_id"] for r in rows("SELECT employee_id FROM employees")] == ["REAL-1"]
    assert [r["employee_id"] for r in rows("SELECT employee_id FROM attendance")] == ["REAL-1"]
    assert [r["employee_id"] for r in rows("SELECT employee_id FROM scan_log")] == ["REAL-1"]
    assert rows("SELECT username FROM users")[0]["username"] == "admin"
    assert len(audit_service.list_audit(limit=1000)) == audit_before   # audit log is append-only
    assert audit_service.verify_chain()["ok"]
    assert not any(seed_demo.clear().values())                          # clearing again is harmless
