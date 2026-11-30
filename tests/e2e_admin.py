# tests/e2e_admin.py
# End-to-end admin portal run in Microsoft Edge (not part of the pytest suite).
#
#   .venv\Scripts\python tests\e2e_admin.py --out <folder for screenshots and scratch data>
#
# Starts FaceTrack on port 8013 with a scratch database in --out (data/ is untouched),
# seeds a few labelled sample employees and attendance records, then drives the admin
# portal: login, history filters and Excel export, manual entry with confirmation and
# original value, register employee with rejected and accepted photos, replace photos,
# delete face data, 401 redirect, logout, employee-role refusal. Screenshots of every
# screen are taken at 1366x768 and 1920x1080 and checked for horizontal overflow.
# Photos come from InsightFace's public sample image, not real employees.
import argparse
import io
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import bcrypt
import cv2
import httpx

ROOT = Path(__file__).resolve().parent.parent
PORT = 8013
BASE = f"https://127.0.0.1:{PORT}"
PASSWORD = "e2e-admin-pass"
KL = ZoneInfo("Asia/Kuala_Lumpur")
results: list[tuple[str, bool, str]] = []

# Stage 1 (TLS): the server runs over HTTPS with a self-signed certificate made for this run.
sys.path.insert(0, str(ROOT / "scripts"))
from make_dev_cert import make_cert  # noqa: E402
import e2e_db  # noqa: E402  (SQLite or PostgreSQL, see tests/e2e_db.py)

CERT = None  # path of this run's certificate; the scripts' own HTTP calls verify against it
SIZES = {"1366": (1366, 768), "1920": (1920, 1080)}


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" | {detail}" if detail else ""), flush=True)


def make_photos(out: Path) -> tuple[Path, Path]:
    import insightface
    from insightface.app import FaceAnalysis
    img = insightface.data.get_image("t1")
    fa = FaceAnalysis(name="buffalo_l", root=str(ROOT / "models"), allowed_modules=["detection"])
    fa.prepare(ctx_id=-1)
    face = sorted(fa.get(img), key=lambda f: f.bbox[0])[4]
    x1, y1, x2, y2 = [int(v) for v in face.bbox]
    w, h = x2 - x1, y2 - y1
    single = img[max(0, y1 - h):y2 + h, max(0, x1 - w):x2 + w]
    inputs = out / "inputs"
    inputs.mkdir(exist_ok=True)
    cv2.imwrite(str(inputs / "single-face.jpg"), single)
    cv2.imwrite(str(inputs / "group-photo.jpg"), img)
    return inputs / "single-face.jpg", inputs / "group-photo.jpg"


def start_server(out: Path) -> subprocess.Popen:
    env = e2e_db.server_env(dict(os.environ, ADMIN_PASSWORD=PASSWORD), out)
    global CERT
    CERT, key = make_cert(out / "certs")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--port", str(PORT),
                             "--ssl-keyfile", str(key), "--ssl-certfile", str(CERT)],
                            cwd=ROOT, env=env, stdout=open(out / "server.log", "w"), stderr=subprocess.STDOUT)
    for _ in range(60):
        try:
            if httpx.get(f"{BASE}/admin", verify=str(CERT)).status_code == 200:
                return proc
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    proc.kill()
    raise SystemExit("server did not start")


def seed() -> dict:
    """A few labelled sample employees and attendance days (is_demo = 1)."""
    people = [("S-1001", "Maya Calloway", "Engineering"), ("S-1002", "Omar Hadley", "Engineering"),
              ("S-1003", "Lena Brookfield", "Finance"), ("S-1004", "Aisha Rahman", "Human Resources"),
              ("S-1005", "Daniel Tan", "Operations"), ("S-1006", "Mei Ling", "Marketing"),
              ("S-1007", "Arjun Nair", "Customer Support"), ("S-1008", "Siti Aminah", "Finance")]
    today = datetime.now(KL).date()
    db = e2e_db.connect()
    for emp_id, name, dept in people:
        db.execute("INSERT INTO employees (employee_id, full_name, department, work_email, face_status, "
                   "consent_status, is_demo, created_at) VALUES (?, ?, ?, ?, 'not_registered', 'not_given', 1, ?)",
                   (emp_id, name, dept, f"{emp_id.lower()}@example.com", f"{today - timedelta(days=30)}T09:00:00+08:00"))
    ts = lambda d, hm: f"{d.isoformat()}T{hm}:00+08:00"
    for back in range(1, 5):
        d = today - timedelta(days=back)
        for i, (emp_id, _, _) in enumerate(people):
            door = "Welcome Door" if i % 3 else "Second Door"
            cin = f"08:{40 + (i * 3 + back) % 20:02d}" if i % 4 else f"09:{(i + back * 7) % 30:02d}"
            if back == 2 and i == 2:      # forgot to check out
                db.execute("INSERT INTO attendance (employee_id, date, entrance_id, clock_in, source, is_demo) "
                           "VALUES (?, ?, ?, ?, 'face', 1)", (emp_id, d.isoformat(), door, ts(d, cin)))
                continue
            cout = f"{17 + (i + back) % 2}:{(i * 7 + back * 3) % 60:02d}"
            db.execute("INSERT INTO attendance (employee_id, date, entrance_id, clock_in, clock_out, status, source, is_demo) "
                       "VALUES (?, ?, ?, ?, ?, 'Complete', 'face', 1)", (emp_id, d.isoformat(), door, ts(d, cin), ts(d, cout)))
    for i, (emp_id, _, _) in enumerate(people[:5]):   # today: some still checked in
        db.execute("INSERT INTO attendance (employee_id, date, entrance_id, clock_in, source, is_demo) "
                   "VALUES (?, ?, 'Welcome Door', ?, 'face', 1)", (emp_id, today.isoformat(), ts(today, f"08:{45 + i * 3}")))
    db.execute("INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, 'employee', ?)",
               ("staff", bcrypt.hashpw(b"staff-pass-1", bcrypt.gensalt(4)).decode(), ts(today, "08:00")))
    db.commit()
    db.close()
    return {"missing": (people[2][0], (today - timedelta(days=2)).isoformat()), "today": today.isoformat()}


def shoot(page, out: Path, name: str):
    """Screenshot at both sizes and check there is no horizontal overflow."""
    page.evaluate("document.activeElement && document.activeElement.blur && document.activeElement.blur()")
    page.evaluate("document.querySelector('#chartTip') && (document.querySelector('#chartTip').hidden = true)")
    for label, (w, h) in SIZES.items():
        page.set_viewport_size({"width": w, "height": h})
        page.wait_for_timeout(250)
        page.evaluate("window.scrollTo(0, 0)")
        page.screenshot(path=str(out / f"admin-{name}-{label}.png"))
        if name.endswith("dashboard"):
            page.screenshot(path=str(out / f"admin-{name}-{label}-full.png"), full_page=True)
        over = page.evaluate("""() => {
            const page = document.documentElement.scrollWidth - document.documentElement.clientWidth;
            const tables = [...document.querySelectorAll('.table-wrap')].filter(t => t.offsetParent)
              .map(t => t.scrollWidth - t.clientWidth);
            return {page, table: Math.max(0, ...tables)};
        }""")
        check(f"{name} at {label}: no horizontal overflow", over["page"] <= 0 and over["table"] <= 0, str(over))
    page.set_viewport_size({"width": 1366, "height": 768})


def visible(page, view):
    return page.locator(f'[data-view="{view}"]').is_visible()


def run(out: Path):
    from openpyxl import load_workbook
    from playwright.sync_api import sync_playwright

    single, group = make_photos(out)
    server = start_server(out)
    try:
        info = seed()
        # the project's own sample data (30 DEMO employees, 60 weekdays) for the dashboard
        env = e2e_db.server_env(dict(os.environ, ADMIN_PASSWORD=PASSWORD), out)
        seeded = subprocess.run([sys.executable, "scripts/seed_demo.py"], cwd=ROOT, env=env,
                                capture_output=True, text=True)
        check("seed_demo.py runs against the scratch database", seeded.returncode == 0,
              seeded.stdout.strip().splitlines()[-1] if seeded.stdout.strip() else seeded.stderr[-200:])
        with sync_playwright() as pw:
            b = pw.chromium.launch(channel="msedge", headless=True)
            ctx = b.new_context(ignore_https_errors=True, viewport={"width": 1366, "height": 768}, accept_downloads=True)
            page = ctx.new_page()

            # ── Login ────────────────────────────────────────────────────
            page.goto(f"{BASE}/admin")
            page.locator('[data-view="login"]').wait_for(state="visible")
            check("unauthenticated /admin shows Login", True)
            shoot(page, out, "1-login")
            page.fill("#loginUser", "admin"); page.fill("#loginPass", "wrong")
            page.click("#loginForm button[type=submit]")
            page.locator("#loginError").wait_for(state="visible")
            check("wrong password: generic error", page.inner_text("#loginError") == "Incorrect username or password.")
            page.fill("#loginUser", "admin"); page.fill("#loginPass", PASSWORD)
            page.click("#loginForm button[type=submit]")
            page.locator('[data-view="history"]').wait_for(state="visible")
            page.locator("#historyBody tr").first.wait_for()
            page.wait_for_function("document.querySelector('#historyCount').textContent.startsWith('Showing')")
            check("login -> Attendance history", True)
            check("header shows the admin and Log out", page.inner_text("#whoName") == "admin" and page.is_visible("#logoutBtn"))
            auth_cookie = [c for c in ctx.cookies() if c["name"].startswith("facetrack_")]
            check("served over HTTPS; login cookie is Secure, HttpOnly, SameSite=Lax",
                  page.url.startswith("https://") and len(auth_cookie) == 1 and auth_cookie[0]["secure"]
                  and auth_cookie[0]["httpOnly"] and auth_cookie[0]["sameSite"] == "Lax",
                  str([{k: v for k, v in c.items() if k in ("name", "secure", "httpOnly", "sameSite")} for c in auth_cookie]))
            check("Dashboard tab in the navigation", page.locator('[data-nav="dashboard"]').is_visible())

            # ── History ──────────────────────────────────────────────────
            headers = page.locator('[data-view="history"] thead th').all_inner_texts()
            want = ["DATE", "EMPLOYEE NAME", "EMPLOYEE ID", "DEPARTMENT", "ENTRANCE", "CLOCK IN", "CLOCK OUT", "DURATION", "STATUS"]
            check("history columns", [h.upper() for h in headers[:9]] == want, str(headers))
            rows = page.locator("#historyBody tr")
            statuses = set(page.locator("#historyBody .status").all_inner_texts())
            check("statuses include computed Checked in and Missing out",
                  {"Complete", "Missing out", "Checked in"} <= statuses, str(statuses))
            shoot(page, out, "2-history")
            for label, (w, h), min_rows in (("1366", SIZES["1366"], 6), ("1920", SIZES["1920"], 10)):
                page.set_viewport_size({"width": w, "height": h})
                page.wait_for_timeout(200)
                m = page.evaluate("""() => {
                    const wrap = document.querySelector('[data-view="history"] .table-wrap').getBoundingClientRect();
                    const rows = [...document.querySelectorAll('#historyBody tr')]
                      .filter(r => r.getBoundingClientRect().bottom <= Math.min(wrap.bottom, innerHeight) + 1).length;
                    const exp = document.querySelector('#exportBtn').getBoundingClientRect();
                    const foot = document.querySelector('[data-view="history"] .table-foot').getBoundingClientRect();
                    const wrapped = [...document.querySelectorAll('#historyBody tr')].slice(0, 5)
                      .some(r => r.getBoundingClientRect().height > 60);
                    return {rows, exportVisible: exp.bottom <= innerHeight, footVisible: foot.bottom <= innerHeight, wrapped};
                }""")
                check(f"history at {label}: export visible, {min_rows}+ rows, footer on screen, rows on one line",
                      m["exportVisible"] and m["footVisible"] and m["rows"] >= min_rows and not m["wrapped"], str(m))
            page.set_viewport_size({"width": 1366, "height": 768})

            before = page.inner_text("#historyBody")
            page.wait_for_timeout(2200)
            check("no live timer in history (table unchanged after 2 s)", page.inner_text("#historyBody") == before)

            page.select_option("#fStatus", "Checked in")
            page.click("#filterForm button[type=submit]")
            page.wait_for_function("[...document.querySelectorAll('#historyBody .status')].every(s => s.textContent === 'Checked in')")
            open_rows = page.locator("#historyBody tr").all_inner_texts()
            check("status filter Checked in: open rows show Not yet and no duration",
                  open_rows and all("Not yet" in r and "\t-\t" in r for r in open_rows), f"{len(open_rows)} rows")

            page.click("#resetFilters")
            page.select_option("#fDepartment", "Finance")
            page.click("#filterForm button[type=submit]")
            page.wait_for_function("[...document.querySelectorAll('#historyBody tr')].every(r => r.children[3].textContent === 'Finance')")
            n_table = page.locator("#historyBody tr").count()
            check("department filter", n_table > 0, f"{n_table} Finance rows")
            with page.expect_download() as dl:
                page.click("#exportBtn")
            wb = load_workbook(io.BytesIO(Path(dl.value.path()).read_bytes()))
            xl = list(wb["Attendance"].iter_rows(values_only=True))
            check("Excel export uses the same filters and has Department",
                  "Department" in xl[0] and len(xl) - 1 == n_table and {r[2] for r in xl[1:]} == {"Finance"},
                  f"{len(xl) - 1} rows in file, {n_table} on screen")

            # ── Manual entry ─────────────────────────────────────────────
            page.click("#resetFilters")
            page.click("text=Add manual entry")
            page.locator('[data-view="manual"]').wait_for(state="visible")
            page.click("#manualForm button[type=submit]")
            errs = page.locator("#manualForm .field.invalid").count()
            check("manual entry: empty form blocked, reason required",
                  errs >= 3 and "reason is required" in page.inner_text('[data-field="reason"] .err'))
            emp, day = info["missing"]
            page.select_option("#mEmployee", emp)
            page.fill("#mDate", day)
            page.dispatch_event("#mDate", "change")
            page.locator("#existingBox").wait_for(state="visible")
            check("existing record shown before editing", "Missing out" in page.inner_text("#existingBox"))
            page.fill("#mOut", "18:05")
            page.fill("#mReason", "Forgot to check out, confirmed by manager")
            page.click("#manualForm button[type=submit]")
            page.locator("#manualDialog").wait_for(state="visible")
            dlg = page.inner_text("#manualDialog")
            check("confirm dialog before saving", "Forgot to check out" in dlg and "original value is kept" in dlg)
            shoot(page, out, "3-manual-confirm")
            page.click("#manualConfirm")
            page.locator('[data-view="history"]').wait_for(state="visible")
            page.locator("#toast").wait_for(state="visible")
            check("entry saved, toast mentions audit log", "audit log" in page.inner_text("#toast"))
            page.goto(f"{BASE}/admin#/manual?employee={emp}&date={day}")
            page.locator("#originalCard").wait_for(state="visible")
            orig = page.inner_text("#originalCard")
            check("save toast does not follow the admin to the next screen", not page.is_visible("#toast"))
            check("editing again shows the original value (kept)", "None" in orig and "Face scan" in orig, orig.replace("\n", " ")[:120])
            shoot(page, out, "4-manual-edit")

            # ── Register employee ────────────────────────────────────────
            page.click('[data-nav="register"]')
            page.locator('[data-view="register"]').wait_for(state="visible")
            check("photo upload locked before details are saved",
                  page.locator('[data-photo="front"] [data-input]').is_disabled() and page.locator("#cConsent").is_disabled())
            shoot(page, out, "5-register")
            page.fill("#dName", "Test Person"); page.fill("#dId", "E2E-ADM-1")
            page.select_option("#dDept", "Engineering"); page.fill("#dEmail", "not-an-email")
            page.click("#saveDetailsBtn")
            page.locator('[data-field="work_email"].invalid').wait_for()
            check("invalid email shown on the field", "valid email" in page.inner_text('[data-field="work_email"] .err'))
            page.fill("#dEmail", "test.person@example.com")
            page.click("#saveDetailsBtn")
            page.locator("#faceFor").wait_for(state="visible")
            check("details saved; photos still locked until both boxes ticked",
                  page.locator('[data-photo="front"] [data-input]').is_disabled())
            page.check("#cConsent")
            check("one box is not enough", page.locator('[data-photo="front"] [data-input]').is_disabled())
            page.check("#cIdentity")
            check("both boxes unlock the upload", page.locator('[data-photo="front"] [data-input]').is_enabled())
            page.set_input_files('[data-photo="front"] [data-input]', str(group))
            page.click("#registerFaceBtn")
            page.locator("#faceResult.bad").wait_for(timeout=60000)
            fb = page.inner_text('[data-photo="front"] [data-result]')
            check("group photo rejected with plain reason", fb.startswith("Rejected: More than one face"), fb)
            shoot(page, out, "6-register-rejected")
            page.set_input_files('[data-photo="front"] [data-input]', str(single))
            page.set_input_files('[data-photo="left"] [data-input]', str(single))
            page.click("#registerFaceBtn")
            page.locator("#faceResult.ok").wait_for(timeout=60000)
            check("single-face photos accepted, face registered",
                  "Face registered for Test Person" in page.inner_text("#faceResult")
                  and page.inner_text('[data-photo="front"] [data-result]').startswith("Accepted"))
            shoot(page, out, "7-register-accepted")

            # ── Employees, replace, delete ───────────────────────────────
            page.click('[data-nav="employees"]')
            row = page.locator("#employeeBody tr", has_text="E2E-ADM-1")
            row.wait_for()
            check("employees list shows ID, name, department, role, face status",
                  all(s in row.inner_text() for s in ("Test Person", "E2E-ADM-1", "Engineering", "Employee", "Registered")))
            shoot(page, out, "8-employees")
            row.locator("text=Replace photos").click()
            page.locator("#registerTitle", has_text="Replace face photos").wait_for()
            page.check("#cConsent"); page.check("#cIdentity")
            page.set_input_files('[data-photo="front"] [data-input]', str(single))
            page.click("#registerFaceBtn")
            page.locator("#faceResult.ok").wait_for(timeout=60000)
            check("replace photos works", "Face replaced" in page.inner_text("#faceResult"))

            page.click('[data-nav="employees"]')
            row = page.locator("#employeeBody tr", has_text="E2E-ADM-1")
            row.locator("text=Delete face data").click()
            page.locator("#deleteDialog").wait_for(state="visible")
            dtext = page.inner_text("#deleteDialog")
            check("delete dialog states exactly what is deleted and kept",
                  all(s in dtext for s in ("Test Person (E2E-ADM-1, Engineering)", "encrypted face template",
                                           "consent and identity-check record", "Kept", "attendance records", "audit log")))
            page.fill("#delReason", "Left the company")
            shoot(page, out, "9-delete-confirm")
            page.click("#deleteConfirm")
            page.locator("#toast", has_text="audit log").wait_for()
            page.locator("#employeeBody tr", has_text="E2E-ADM-1").locator("text=Not registered").wait_for()
            check("face data deleted, status Not registered", True)
            with httpx.Client(base_url=BASE, verify=str(CERT)) as c:
                c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
                audit = c.get("/api/audit").json()
            actions = [(e["action"], e["target"], e["reason"]) for e in audit["entries"]]
            check("delete logged in the audit trail with reason",
                  ("delete_face_data", "E2E-ADM-1", "Left the company") in actions and audit["chain"]["ok"])
            check("manual entry and registrations logged",
                  any(a[0] == "manual_entry" for a in actions) and sum(a[0] == "register_employee" for a in actions) >= 2
                  and any(a[0] == "replace_face_data" for a in actions))

            # ── Dashboard ────────────────────────────────────────────────
            page.click('[data-nav="dashboard"]')
            page.locator('[data-view="dashboard"]').wait_for(state="visible")
            page.locator("#histChart svg").wait_for()
            check("Sample data label shown when demo rows are included", page.is_visible("#sampleBadge"))
            avg = page.inner_text('[data-k="avg_clock_in"]')
            check("tiles: average clock-in, on time, working day, missing out, today",
                  len(avg) == 5 and avg[2] == ":" and page.inner_text('[data-k="on_time_share"]').endswith("%")
                  and "h" in page.inner_text('[data-k="avg_duration"]')
                  and page.inner_text('[data-k="missing_out"]').isdigit()
                  and page.inner_text('[data-k="checked_in_now"]').isdigit(), avg)
            n_hours = page.locator("#histTable tr").count()
            orange_bars = page.locator('#histChart path[fill="var(--orange)"]').count()
            check("histogram: one column per hour, busiest hour highlighted, data table",
                  page.locator("#histChart path.mark").count() >= 3 and orange_bars == 1 and n_hours >= 4)
            check("every chart has a text alternative",
                  all(page.get_attribute(f"{c} svg", "aria-label") for c in ("#histChart", "#lateChart", "#deptChart")))
            check("department dot plot and table: six departments", page.locator("#deptTable tr").count() == 6
                  and page.locator("#deptChart circle.mark").count() == 6)
            check("histogram axis labels and units",
                  "Hour of clock-in (Kuala Lumpur time)" in page.inner_text("#histChart") and "Clock-ins (count)" in page.inner_text("#histChart"))
            page.focus("#histChart [data-tip]")
            check("keyboard focus shows a tooltip", page.is_visible("#chartTip") and "clock-ins" in page.inner_text("#chartTip"))
            page.keyboard.press("Tab")
            dash_text = page.inner_text('[data-view="dashboard"]')
            names = ["Maya Calloway", "Omar Hadley", "Test Person", "Aina Hartwell", "Grace", "DEMO-0", "S-100"]
            check("aggregates only: no employee names or IDs on the dashboard", not any(n in dash_text for n in names))
            check("attendance-management-only note shown", "not for productivity or performance tracking" in dash_text)
            page.wait_for_timeout(2200)
            check("no live updates (dashboard unchanged after 2 s)", page.inner_text('[data-view="dashboard"]') == dash_text)
            shoot(page, out, "11-dashboard")

            page.select_option("#dbDept", "Engineering")
            page.click("#dashFilters button[type=submit]")
            page.wait_for_function("document.querySelectorAll('#deptTable tr').length === 1")
            check("department filter scopes every figure", "Engineering" in page.inner_text("#dashPeriod")
                  and page.inner_text("#deptTable") .startswith("Engineering"))
            summary = page.evaluate("fetch('/api/dashboard/summary?' + new URL(document.querySelector('#powerBiBtn').href).searchParams).then(r => r.json())")
            with page.expect_download() as dl:
                page.click("#powerBiBtn")
            wb = load_workbook(io.BytesIO(Path(dl.value.path()).read_bytes()))
            pbi = list(wb["Attendance"].iter_rows(values_only=True))
            check("Power BI export: required columns, same filters, one Excel table",
                  list(pbi[0]) == ["Date", "Employee ID", "Department", "Entrance", "Clock in", "Clock out",
                                   "Hour of day", "Duration (hours)", "Status", "Late flag"]
                  and len(pbi) - 1 == summary["overall"]["records"] and {r[2] for r in pbi[1:]} == {"Engineering"}
                  and "FaceTrackAttendance" in wb["Attendance"].tables,
                  f"{len(pbi) - 1} rows, {summary['overall']['records']} on screen")

            page.click('[data-preset="7"]')
            page.wait_for_function(f"document.querySelector('#dbFrom').value === '{(date.fromisoformat(info['today']) - timedelta(days=6)).isoformat()}'")
            page.wait_for_function("document.querySelector('#dashPeriod').textContent.includes('(7 days)')")
            check("Last 7 days preset", True)
            before_share = page.inner_text('[data-k="on_time_share"]')
            page.fill("#cutoffInput", "08:30")
            page.click("#cutoffForm button[type=submit]")
            page.wait_for_function("document.querySelector('[data-k=\"on_time_share\"]').textContent !== " + repr(before_share))
            check("late cutoff is adjustable from the dashboard", "after 08:30" in page.inner_text('[data-view="dashboard"]'),
                  f"on time {before_share} -> {page.inner_text('[data-k=\"on_time_share\"]')}")
            page.fill("#cutoffInput", "09:00")
            page.click("#cutoffForm button[type=submit]")
            page.wait_for_function("document.querySelector('#cutoffInput').value === '09:00'")
            page.select_option("#dbDept", "")
            page.click('[data-preset="30"]')
            page.locator("#deptTable tr").nth(5).wait_for()
            page.set_viewport_size({"width": 1920, "height": 1080})
            page.wait_for_timeout(400)
            w_big = page.evaluate("document.querySelector('#histChart svg').getBoundingClientRect().width")
            page.set_viewport_size({"width": 1366, "height": 768})
            page.wait_for_timeout(400)
            w_small = page.evaluate("document.querySelector('#histChart svg').getBoundingClientRect().width")
            fits = page.evaluate("[...document.querySelectorAll('.chart svg')].every(s => s.getBoundingClientRect().right <= s.closest('.chart-card').getBoundingClientRect().right + 1)")
            check("charts redraw to fit the card at each size", w_big > w_small and fits, f"{w_small:.0f}px -> {w_big:.0f}px")

            # ── Session handling ─────────────────────────────────────────
            check("nothing stored in browser storage",
                  page.evaluate("localStorage.length + sessionStorage.length") == 0 and page.evaluate("document.cookie") == "")
            ctx.clear_cookies()
            page.click('[data-nav="history"]')
            page.locator('[data-view="login"]').wait_for(state="visible")
            check("401 -> Login with a clear message", "session has ended" in page.inner_text("#loginNotice"))
            page.fill("#loginUser", "admin"); page.fill("#loginPass", PASSWORD)
            page.click("#loginForm button[type=submit]")
            page.locator('[data-view="history"]').wait_for(state="visible")
            check("after logging in again, back to the page that was requested", page.url.endswith("#/history"))
            page.click("#logoutBtn")
            page.locator('[data-view="login"]').wait_for(state="visible")
            check("Log out returns to Login", "logged out" in page.inner_text("#loginNotice"))

            page.fill("#loginUser", "staff"); page.fill("#loginPass", "staff-pass-1")
            page.click("#loginForm button[type=submit]")
            page.locator('[data-view="no-access"]').wait_for(state="visible")
            check("employee role sees administrators-only message", "administrators only" in page.inner_text('[data-view="no-access"]'))
            check("no stale toast left over from an earlier screen", not page.is_visible("#toast"))
            check("header says Signed in (not Admin workspace) for an employee account",
                  page.inner_text("#whoLabel").lower() == "signed in" and page.inner_text("#whoName") == "staff")
            shoot(page, out, "10-no-access")
            b.close()
    finally:
        server.terminate()
        server.wait(10)

    written = [p.name for p in out.rglob("*") if p.suffix.lower() in (".jpg", ".jpeg", ".png")
               and "inputs" not in p.parts and not p.name.startswith("admin-")]
    check("no photos written by the server", not written and not (out / "enrollment").exists(), str(written))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--database-url", default="",
                    help="run on this PostgreSQL scratch database (recreated; name must contain 'e2e' or 'test'); "
                         "default: a new SQLite file in --out")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    print(f"Database: {e2e_db.configure(args.database_url, args.out)}", flush=True)
    run(args.out)
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
    sys.exit(1 if failed else 0)
