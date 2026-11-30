# tests/e2e_kiosk.py
# End-to-end kiosk run in Microsoft Edge with a fake camera (not part of the pytest suite).
#
#   .venv\Scripts\python tests\e2e_kiosk.py --out <folder for screenshots and scratch data>
#
# What it does:
#   1. Builds two fake-camera videos (640x480, Y4M) from InsightFace's public sample photo:
#      one person who will be registered, one stranger. No real employee photos are used.
#   2. Starts FaceTrack on port 8012 with a scratch database in --out (data/ is untouched).
#   3. Registers the first person through the admin API.
#   4. Drives the kiosk in Edge: camera allowed, scan, check in, rescan, check out,
#      30-second inactivity return, already checked out, 3 failed scans by the stranger,
#      camera denied, and preview mode (no requests).
# Needs: requirements-dev.txt installed, Microsoft Edge, and the face models in models/.
import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

import cv2
import httpx
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
PORT = 8012
BASE = f"https://127.0.0.1:{PORT}"
results: list[tuple[str, bool, str]] = []

# Stage 1 (TLS): the server runs over HTTPS with a self-signed certificate made for this run.
sys.path.insert(0, str(ROOT / "scripts"))
from make_dev_cert import make_cert  # noqa: E402
import e2e_db  # noqa: E402  (SQLite or PostgreSQL, see tests/e2e_db.py)

CERT = None  # path of this run's certificate; the scripts' own HTTP calls verify against it


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" | {detail}" if detail else ""), flush=True)


def write_y4m(path: Path, bgr: np.ndarray, frames: int = 30) -> None:
    """Fake-camera file: the same 640x480 frame repeated (Edge loops it)."""
    h, w = bgr.shape[:2]
    yuv = cv2.cvtColor(bgr, cv2.COLOR_BGR2YUV_I420).tobytes()
    with path.open("wb") as f:
        f.write(f"YUV4MPEG2 W{w} H{h} F15:1 Ip A1:1 C420jpeg\n".encode())
        for _ in range(frames):
            f.write(b"FRAME\n" + yuv)


def make_media(out: Path) -> tuple[Path, Path, bytes]:
    """640x480 windows cut from the sample photo around two people (no resizing)."""
    import insightface
    from insightface.app import FaceAnalysis
    img = insightface.data.get_image("t1")  # public sample group photo shipped with InsightFace
    fa = FaceAnalysis(name="buffalo_l", root=str(ROOT / "models"), allowed_modules=["detection", "recognition"])
    fa.prepare(ctx_id=-1)
    faces = sorted(fa.get(img), key=lambda f: f.bbox[0])

    def window(face):
        cx, cy = (face.bbox[0] + face.bbox[2]) / 2, (face.bbox[1] + face.bbox[3]) / 2
        x = int(min(max(0, cx - 320), img.shape[1] - 640))
        y = int(min(max(0, cy - 220), img.shape[0] - 480))
        win = img[y:y + 480, x:x + 640].copy()
        # keep only this person: blank out other faces in the window
        for other in faces:
            if other is face:
                continue
            ox1, oy1, ox2, oy2 = [int(v) for v in other.bbox]
            cv2.rectangle(win, (ox1 - x - 20, oy1 - y - 30), (ox2 - x + 20, oy2 - y + 30), (200, 200, 200), -1)
        return win

    member, stranger = window(faces[4]), window(faces[0])
    write_y4m(out / "member.y4m", member)
    write_y4m(out / "stranger.y4m", stranger)
    ok, jpg = cv2.imencode(".jpg", member, [cv2.IMWRITE_JPEG_QUALITY, 95])
    return out / "member.y4m", out / "stranger.y4m", jpg.tobytes()


def start_server(out: Path) -> subprocess.Popen:
    env = e2e_db.server_env(dict(os.environ, ADMIN_PASSWORD="e2e-admin-pass"), out)
    global CERT
    CERT, key = make_cert(out / "certs")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--port", str(PORT),
                             "--ssl-keyfile", str(key), "--ssl-certfile", str(CERT)],
                            cwd=ROOT, env=env, stdout=open(out / "server.log", "w"), stderr=subprocess.STDOUT)
    for _ in range(60):
        try:
            if httpx.get(f"{BASE}/kiosk", verify=str(CERT)).status_code == 200:
                return proc
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    proc.kill()
    raise SystemExit("server did not start")


def register(photo: bytes) -> None:
    with httpx.Client(base_url=BASE, timeout=60, verify=str(CERT)) as c:
        assert c.post("/api/auth/login", json={"username": "admin", "password": "e2e-admin-pass"}).status_code == 200
        r = c.post("/api/employees", json={"employee_id": "E2E-001", "full_name": "Sample Person",
                                           "department": "Engineering", "work_email": "sample@example.com"})
        check("register employee details", r.status_code == 201, str(r.status_code))
        r = c.post("/api/employees/E2E-001/face", files={"front": ("front.jpg", photo, "image/jpeg")},
                   data={"consent_confirmed": "true", "identity_checked": "true"})
        check("register face (photo deleted after embedding)", r.status_code == 200, str(r.json().get("photos")))


def visible(page, screen: str) -> bool:
    return page.locator(f'[data-screen="{screen}"]').is_visible()


def wait_screen(page, screen: str, timeout_s: float = 30) -> float:
    t = time.perf_counter()
    page.locator(f'[data-screen="{screen}"]').wait_for(state="visible", timeout=timeout_s * 1000)
    return time.perf_counter() - t


def text(page, screen: str) -> str:
    return page.locator(f'[data-screen="{screen}"]').inner_text()


def run(out: Path) -> None:
    from playwright.sync_api import sync_playwright

    member_video, stranger_video, member_photo = make_media(out)
    server = start_server(out)
    try:
        register(member_photo)
        with sync_playwright() as pw:
            def browser(video: Path):
                return pw.chromium.launch(channel="msedge", headless=True, args=[
                    "--use-fake-device-for-media-stream", f"--use-file-for-fake-video-capture={video}"])

            # ── Registered person: allow, scan, check in, rescan, check out ─────
            b = browser(member_video)
            ctx = b.new_context(ignore_https_errors=True, viewport={"width": 1366, "height": 768}, permissions=["camera"])
            # Record each frame the page uploads (size and type), measured inside the browser,
            # because Playwright does not expose multipart upload bodies.
            ctx.add_init_script("""
                window.__frames = [];
                window.__perScan = [];
                const realFetch = window.fetch;
                window.fetch = async (url, opts) => {
                  if (String(url).endsWith('/api/kiosk/scan') && opts && opts.body instanceof FormData) {
                    const imgs = opts.body.getAll('image');
                    window.__perScan.push(imgs.length);
                    for (const img of imgs) {
                      const bmp = await createImageBitmap(img);
                      window.__frames.push([bmp.width, bmp.height, img.type]);
                    }
                  }
                  return realFetch(url, opts);
                };
            """)
            page = ctx.new_page()

            page.goto(f"{BASE}/kiosk?entrance=welcome")
            page.locator("#cameraBadge", has_text="Camera ready").wait_for(timeout=15000)
            check("camera allowed: badge shows Camera ready", True)
            check("kiosk served over HTTPS as a secure context (camera allowed)",
                  page.url.startswith("https://") and page.evaluate("window.isSecureContext"), page.url)
            page.screenshot(path=str(out / "e2e-1-start.png"))

            page.click("#startScanBtn")
            secs = wait_screen(page, "checked-in", 45)
            t = text(page, "checked-in")
            check("scan -> Checked in", True, f"{secs:.1f}s from Start (first scan includes model loading)")
            check("checked in shows name, employee ID and department",
                  all(s in t for s in ("Welcome, Sample Person", "E2E-001", "Engineering")))
            check("door unlock shown with entrance", "DOOR UNLOCKED · WELCOME DOOR" in t.upper())
            check("first-time guide offered after first check-in",
                  page.locator('[data-screen="checked-in"] [data-guide-offer]').is_visible())
            e1 = page.locator('[data-screen="checked-in"] [data-bind="elapsed"]').inner_text()
            page.wait_for_timeout(2100)
            e2 = page.locator('[data-screen="checked-in"] [data-bind="elapsed"]').inner_text()
            rem = page.locator('[data-screen="checked-in"] [data-bind="remaining"]').inner_text()
            check("live timer ticks in the browser", e1 != e2, f"{e1} -> {e2}, remaining {rem}")
            frames = [tuple(f) for f in page.evaluate("window.__frames")]
            check("frames sent as 640x480 JPEG", frames and all(f == (640, 480, "image/jpeg") for f in frames),
                  f"{len(frames)} frame(s): {set(frames)}")
            per_scan = page.evaluate("window.__perScan")
            check("each scan sends the liveness window (3 frames)", per_scan and all(n == 3 for n in per_scan),
                  f"frames per request: {per_scan}")
            page.screenshot(path=str(out / "e2e-2-checked-in.png"))

            page.click('[data-screen="checked-in"] [data-action="home"]')
            wait_screen(page, "start", 5)
            page.locator("#cameraBadge", has_text="Camera ready").wait_for(timeout=15000)
            page.click("#startScanBtn")
            secs = wait_screen(page, "already-checked-in", 30)
            t = text(page, "already-checked-in")
            check("rescan -> Already checked in (no duplicate)", "You’re already checked in" in t, f"{secs:.1f}s")
            check("already checked in shows name, ID, department",
                  all(s in t for s in ("Sample Person", "E2E-001", "Engineering")))
            page.screenshot(path=str(out / "e2e-3-already-checked-in.png"))

            page.wait_for_timeout(1500)   # make sure clock-out is later than clock-in
            page.click("#checkoutBtn")
            wait_screen(page, "checked-out", 15)
            t = text(page, "checked-out")
            check("Check out now -> Checked out summary", "CHECKED OUT" in t.upper() and "0h 00m" in t, t.splitlines()[0])
            page.screenshot(path=str(out / "e2e-4-checked-out.png"))

            # 30-second inactivity return (no input on the result screen)
            t0 = time.perf_counter()
            wait_screen(page, "start", 40)
            waited = time.perf_counter() - t0
            check("inactivity return to Start after about 30 s", 28 <= waited <= 33, f"{waited:.1f}s")

            # scan after check-out: summary only
            page.locator("#cameraBadge", has_text="Camera ready").wait_for(timeout=15000)
            page.click("#startScanBtn")
            wait_screen(page, "checked-out", 30)
            t = text(page, "checked-out")
            check("scan after check-out -> already checked out summary",
                  "already checked out today" in t and "No new record was made" in t)
            page.screenshot(path=str(out / "e2e-5-already-checked-out.png"))
            b.close()

            # ── Stranger: 2 failed scans, then the 3rd locks this kiosk for 30 s ─
            b = browser(stranger_video)
            page = b.new_context(ignore_https_errors=True, viewport={"width": 1366, "height": 768}, permissions=["camera"]).new_page()
            page.goto(f"{BASE}/kiosk?entrance=second")
            page.locator("#cameraBadge", has_text="Camera ready").wait_for(timeout=15000)
            page.click("#startScanBtn")
            for attempt in range(1, 3):
                wait_screen(page, "not-identified", 30)
                check(f"stranger scan {attempt} -> We couldn't identify you", True)
                page.click('[data-screen="not-identified"] [data-retry]')
            wait_screen(page, "locked", 30)
            t = text(page, "locked")
            left = int(page.locator("[data-lock-left]").inner_text())
            check("3rd failed scan -> kiosk paused with a countdown and the front desk option",
                  "Too many unsuccessful scans" in t and "front desk" in t.lower() and 25 <= left <= 30,
                  f"{left} s left")
            page.screenshot(path=str(out / "e2e-6-locked-after-3-fails.png"))
            page.wait_for_timeout(2100)
            check("lock countdown ticks", int(page.locator("[data-lock-left]").inner_text()) < left)
            # a scan request while locked is refused by the server, not just hidden by the page
            locked = page.evaluate("""async () => {
                const f = new FormData(); f.append('entrance', 'second');
                for (let i = 0; i < 3; i++) f.append('image', new Blob(['x'], {type: 'image/jpeg'}), 'f.jpg');
                const r = await fetch('/api/kiosk/scan', {method: 'POST', body: f});
                return (await r.json()).state; }""")
            check("server refuses scans at that entrance while locked", locked == "locked", locked)
            page.click('[data-screen="locked"] [data-go="front-desk"]')
            wait_screen(page, "front-desk", 5)
            fd = text(page, "front-desk")
            check("front desk screen reachable, neutral wording at the Second Door",
                  "Please go to the front desk" in fd and "Ask the front desk to record your attendance." in fd
                  and "open the door" not in fd.lower() and "let you in" not in fd.lower())
            check("repeat-failure notices make no door claim", "let you in" not in page.content())
            b.close()

            # ── Camera denied ─────────────────────────────────────────────────
            b = pw.chromium.launch(channel="msedge", headless=True, args=["--use-fake-device-for-media-stream"])
            page = b.new_context(ignore_https_errors=True, viewport={"width": 1366, "height": 768}).new_page()   # camera permission not granted
            page.goto(f"{BASE}/kiosk?entrance=welcome")
            wait_screen(page, "camera-denied", 15)
            t = text(page, "camera-denied")
            check("camera denied -> plain message and front desk option, no door claim",
                  "Camera access is blocked" in t and "Go to the front desk" in t
                  and "ask the front desk" in t.lower() and "open the door" not in t.lower())
            page.screenshot(path=str(out / "e2e-7-camera-denied.png"))
            page.click('[data-screen="camera-denied"] [data-go="front-desk"]')
            wait_screen(page, "front-desk", 5)
            check("front desk reachable from camera denied", True)

            # ── Preview mode: no requests to the API ──────────────────────────
            api_calls = []
            page.on("request", lambda r: api_calls.append(r.url) if "/api/" in r.url else None)
            page.goto(f"{BASE}/kiosk?entrance=welcome&preview=start")
            for option in page.locator("#previewSelect option").all_inner_texts():
                page.select_option("#previewSelect", option)
            page.select_option("#previewSelect", "already-checked-in")
            page.click("#checkoutBtn")
            page.select_option("#previewSelect", "start")
            page.click("#startScanBtn")
            page.wait_for_timeout(500)
            check("preview mode makes no API requests", not api_calls, str(api_calls[:3]))

            page.goto(f"{BASE}/kiosk?entrance=welcome&preview=guide-3")
            g3 = text(page, "guide-3")
            check("guide step 3: Wait for the welcome message (visual, as in the low-fi)",
                  "Wait for the welcome message" in g3 and "door is unlocked" in g3 and "hear" not in g3.lower())
            page.screenshot(path=str(out / "e2e-9-guide-3.png"))
            page.goto(f"{BASE}/kiosk?entrance=second&preview=front-desk")
            page.screenshot(path=str(out / "e2e-9-front-desk-second-door.png"))

            # ── Not identified at 1366x768, re-screenshot ─────────────────────
            screen_of = {"not-identified": "not-identified", "repeat-fail": "not-identified",
                         "checked-in": "checked-in", "already-checked-in": "already-checked-in"}
            for name, screen in screen_of.items():
                page.goto(f"{BASE}/kiosk?entrance=welcome&preview={name}")
                page.wait_for_timeout(300)
                last = page.locator(f'[data-screen="{screen}"] [data-countdown]')
                box = last.bounding_box()
                check(f"{name} fits 1366x768 (countdown visible)", box and box["y"] + box["height"] <= 768,
                      f"countdown bottom at {box['y'] + box['height']:.0f}px" if box else "not found")
                page.screenshot(path=str(out / f"e2e-8-{name}-1366.png"))
            page.goto(f"{BASE}/kiosk?entrance=welcome&preview=spoof-borderline")
            page.wait_for_timeout(300)
            t = text(page, "spoof")
            box = page.locator('[data-screen="spoof"] [data-countdown]').bounding_box()
            check("borderline liveness: not live, try again or front desk, fits 1366x768",
                  "We couldn’t confirm a live face" in t and "Try again or use the front desk" in t
                  and "Live face not detected" not in t and box and box["y"] + box["height"] <= 768)
            page.screenshot(path=str(out / "e2e-8-spoof-borderline-1366.png"))
            b.close()
    finally:
        server.terminate()
        server.wait(10)

    # ── Database after the run ────────────────────────────────────────────────
    db = e2e_db.connect()
    att = [tuple(r) for r in db.execute("SELECT entrance_id, clock_in, clock_out, status, source FROM attendance").fetchall()]
    scans = [r[0] for r in db.execute("SELECT result FROM scan_log ORDER BY id").fetchall()]
    doors = db.execute("SELECT COUNT(*) FROM door_events").fetchone()[0]
    db.close()
    check("one attendance record, Complete", len(att) == 1 and att[0][3] == "Complete", str(att))
    check("scan_log has every scan", scans.count("identified") == 2 and scans.count("already_checked_in") == 1
          and scans.count("not_identified") == 3, str(scans))
    check("door_events logged for each identification", doors == 3, str(doors))
    leftovers = [p.name for p in out.iterdir() if p.suffix in (".jpg", ".jpeg", ".png") and not p.name.startswith("e2e-")]
    check("no camera frames or photos written by the server", not leftovers and not (out / "enrollment").exists(), str(leftovers))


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
