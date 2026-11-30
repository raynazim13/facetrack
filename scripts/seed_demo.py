# scripts/seed_demo.py
# Sample data for the FaceTrack prototype (brief section 8).
#
#   .venv\Scripts\python scripts\seed_demo.py           add sample data (safe to run again)
#   .venv\Scripts\python scripts\seed_demo.py --clear   remove all sample data, nothing else
#
# It writes to the database the app uses: PostgreSQL when DATABASE_URL is set in .env,
# otherwise the SQLite file (stage 3). The same counts are produced on both.
#
# Creates 30 fictional employees (IDs DEMO-001 to DEMO-030, no face data) across the six
# sample departments, and attendance for the last 60 weekdays plus today. Every row is
# flagged is_demo = 1 and is labelled "Sample" in the admin portal.
#
# Patterns: most clock-ins between 08:15 and 09:15, with department differences
# (Operations earliest, Engineering latest) and some late arrivals; working days around
# 9 hours, some shorter or longer; a few days off; a few Missing out records; a few
# manual entries with reasons (each with an audit log entry); today's open check-ins
# for everyone who has arrived (today is included even on a weekend, for demos).
#
# Idempotent: each employee-day is generated from a fixed seed, and rows that already
# exist are skipped, so running it twice adds nothing. Running it on a later day adds
# only the new days.
#
# Hybrid split: run it in the cloud zone (docker compose exec cloud-api python scripts/seed_demo.py).
# Each new demo employee is also queued for the office copy; --clear queues their
# deactivation. Refused in the office zone, which holds no long-term attendance.
#
# --clear deletes demo employees and every attendance, scan and door row that belongs
# to them. Audit log entries are kept: the audit log is append-only by design.
import argparse
import json
import random
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core import timeutil  # noqa: E402
from app.core import zone  # noqa: E402
from app.core.database import get_db, init_db, tables_for  # noqa: E402
from app.services import audit_service, sync_cloud  # noqa: E402

DEMO_PREFIX = "DEMO-"
WEEKDAYS_BACK = 60

FIRST = ["Aina", "Bryan", "Chloe", "Danish", "Elena", "Farid", "Grace", "Hakim", "Irene", "Jun",
         "Kavitha", "Liam", "Maya", "Naufal", "Olivia", "Priya", "Qistina", "Ravi", "Sofia", "Tariq",
         "Umairah", "Victor", "Wei Ling", "Xavier", "Yasmin", "Zachary", "Alya", "Benedict", "Dina", "Ezra"]
LAST = ["Hartwell", "Calloway", "Brookfield", "Delmar", "Everly", "Fairbanks", "Galloway", "Ingram",
        "Jasper", "Kingsley", "Lockwood", "Marlowe", "Northcott", "Oakridge", "Pembrook"]

# Mean clock-in per department, minutes after midnight (Operations early, Engineering late)
DEPT_MEAN = {"Operations": 8 * 60 + 22, "Customer Support": 8 * 60 + 30, "Finance": 8 * 60 + 36,
             "Human Resources": 8 * 60 + 40, "Marketing": 8 * 60 + 47, "Engineering": 8 * 60 + 56}
DEPARTMENTS = list(DEPT_MEAN)

MANUAL_REASONS = [
    ("fix_out", "Forgot to check out, confirmed by manager"),
    ("fix_out", "Left through the front desk after the kiosk closed, time confirmed by security"),
    ("front_desk", "Camera offline at the entrance, checked in at the front desk after an ID check"),
    ("front_desk", "Declined face registration, checked in at the front desk after an ID check"),
]


def demo_employees() -> list[dict]:
    people = []
    for i in range(30):
        dept = DEPARTMENTS[i % len(DEPARTMENTS)]
        name = f"{FIRST[i]} {LAST[(i * 7) % len(LAST)]}"
        people.append({"employee_id": f"{DEMO_PREFIX}{i + 1:03d}", "full_name": name, "department": dept,
                       "work_email": f"{FIRST[i].lower().replace(' ', '.')}.demo{i + 1:02d}@example.com",
                       "role": "admin" if i == 0 else "employee"})
    return people


def working_days(today: date) -> list[date]:
    days, d = [], today - timedelta(days=1)
    while len(days) < WEEKDAYS_BACK:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return sorted(days)


def plan_day(emp: dict, index: int, day: date) -> dict | None:
    """Clock-in, duration and kind for one employee-day, always the same for the same inputs."""
    rng = random.Random(f"{emp['employee_id']}|{day.isoformat()}")
    person = random.Random(emp["employee_id"])
    if rng.random() < 0.04:
        return None  # day off
    habit = person.gauss(0, 7)
    cin = DEPT_MEAN[emp["department"]] + habit + rng.gauss(0, 12)
    cin = min(max(cin, 7 * 60 + 40), 10 * 60 + 20)
    seconds = int(cin * 60) + rng.randint(0, 59)
    u = rng.random()
    if u < 0.04:
        minutes = rng.gauss(330, 30)        # short day
    elif u < 0.09:
        minutes = rng.gauss(630, 25)        # long day
    else:
        minutes = rng.gauss(545, 22)        # about 9 hours
    minutes = min(max(minutes, 240), 720)
    usual = "Welcome Door" if index % 3 else "Second Door"
    other = "Second Door" if usual == "Welcome Door" else "Welcome Door"
    k = rng.random()
    kind = "manual" if k < 0.005 else "missing" if k < 0.011 else "normal"
    return {"seconds": seconds, "minutes": minutes, "entrance": usual if rng.random() < 0.8 else other,
            "kind": kind, "manual": MANUAL_REASONS[rng.randrange(len(MANUAL_REASONS))]}


def _ts(day: date, seconds: float) -> str:
    base = datetime(day.year, day.month, day.day, tzinfo=timeutil.TZ)
    return timeutil.iso(base + timedelta(seconds=int(seconds)))


def seed() -> dict:
    init_db()
    now = timeutil.now()
    today = now.date()
    created = {"employees": 0, "attendance": 0, "manual": 0, "missing_out": 0, "open_today": 0}
    with get_db() as conn:
        admin = conn.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()
        admin_id = admin["id"] if admin else None
        people = demo_employees()
        for emp in people:
            cur = conn.execute(
                "INSERT INTO employees (employee_id, full_name, department, work_email, role, face_status, "
                "consent_status, is_demo, created_at) VALUES (?, ?, ?, ?, ?, 'not_registered', 'not_given', 1, ?) "
                "ON CONFLICT (employee_id) DO NOTHING",
                (emp["employee_id"], emp["full_name"], emp["department"], emp["work_email"], emp["role"],
                 _ts(today - timedelta(days=120), 9 * 3600)))
            created["employees"] += cur.rowcount
            if cur.rowcount:
                sync_cloud.queue_employee(conn, emp["employee_id"])   # hybrid: office copy

        # Today is always included (even on a weekend) so the "Checked in" status and the
        # dashboard's Today figures can be shown in a demo.
        days = working_days(today) + [today]
        for index, emp in enumerate(people):
            for day in days:
                plan = plan_day(emp, index, day)
                if plan is None:
                    continue
                cin = _ts(day, plan["seconds"])
                cout = _ts(day, plan["seconds"] + plan["minutes"] * 60)
                if day == today:
                    if plan["seconds"] > now.hour * 3600 + now.minute * 60 + now.second:
                        continue  # not arrived yet
                    # everyone who has arrived is still checked in: an open record, no status yet
                    row = (cin, None, None, "face", None, None, None, None)
                elif plan["kind"] == "missing":
                    row = (cin, None, "Missing out", "face", None, None, None, None)
                elif plan["kind"] == "manual":
                    kind, reason = plan["manual"]
                    entered = _ts(day + timedelta(days=1), 9 * 3600 + 15 * 60)
                    if kind == "fix_out":   # a face check-in with no check-out, corrected by an admin
                        original = json.dumps({"entrance_id": plan["entrance"], "clock_in": cin, "clock_out": None,
                                               "status": "Missing out", "source": "face", "manual_reason": None})
                        row = (cin, cout, "Manually entered", "face", reason, original, admin_id, entered)
                    else:                    # a front desk check-in entered by an admin
                        row = (cin, cout, "Manually entered", "manual", reason, None, admin_id, entered)
                else:
                    row = (cin, cout, "Complete", "face", None, None, None, None)

                cur = conn.execute(
                    "INSERT INTO attendance (employee_id, date, entrance_id, clock_in, clock_out, status, source, "
                    "manual_reason, original_value, entered_by, entered_at, is_demo) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1) ON CONFLICT (employee_id, date) DO NOTHING",
                    (emp["employee_id"], day.isoformat(), plan["entrance"], *row))
                if not cur.rowcount:
                    continue  # already there: nothing new, no new audit entry
                created["attendance"] += 1
                if row[2] == "Missing out":
                    created["missing_out"] += 1
                if day == today and row[1] is None:
                    created["open_today"] += 1
                if row[2] == "Manually entered":
                    created["manual"] += 1
                    audit_service.log_action(
                        "manual_entry", actor_admin_id=admin_id,
                        target=f"{emp['employee_id']} {day.isoformat()} (sample data)",
                        reason=f"[Sample data] {row[4]}", conn=conn)
    return created


def clear() -> dict:
    """Remove demo employees and everything that belongs to them. Nothing else is touched."""
    init_db()
    removed = {}
    with get_db() as conn:
        demo = "SELECT employee_id FROM employees WHERE is_demo = 1"
        for table in ("scan_log", "door_events", "face_templates"):
            if table in tables_for():   # the cloud zone has none of these
                removed[table] = conn.execute(f"DELETE FROM {table} WHERE employee_id IN ({demo})").rowcount
        for (emp_id,) in conn.execute(demo).fetchall():
            sync_cloud.queue_command(conn, "employee_deactivate", employee_id=emp_id)   # hybrid
        removed["attendance"] = conn.execute(
            f"DELETE FROM attendance WHERE is_demo = 1 OR employee_id IN ({demo})").rowcount
        removed["employees"] = conn.execute("DELETE FROM employees WHERE is_demo = 1").rowcount
    return removed


def main() -> None:
    parser = argparse.ArgumentParser(description="Add or remove FaceTrack sample data (is_demo = 1).")
    parser.add_argument("--clear", action="store_true", help="remove all sample data and nothing else")
    args = parser.parse_args()
    if zone.is_office():
        sys.exit("Run the sample data script in the cloud zone: docker compose exec cloud-api python scripts/seed_demo.py")
    if args.clear:
        removed = clear()
        print("Removed sample data:", ", ".join(f"{k} {v}" for k, v in removed.items()))
        print("Audit log entries are kept (the audit log is append-only).")
    else:
        created = seed()
        print("Added sample data:", ", ".join(f"{k} {v}" for k, v in created.items()))
        if not any(created.values()):
            print("Nothing new: the sample data is already there.")


if __name__ == "__main__":
    main()
