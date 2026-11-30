# tests/test_kiosk_ui.py
# Task 6b: the kiosk page is served without login and keeps to the brief's rules.
# (Visual layout is checked with screenshots; these tests guard the rules in the code.)
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
HTML = (STATIC / "kiosk" / "index.html").read_text(encoding="utf-8")
JS = (STATIC / "kiosk" / "kiosk.js").read_text(encoding="utf-8")
CSS = (STATIC / "kiosk" / "kiosk.css").read_text(encoding="utf-8") + (STATIC / "css" / "theme.css").read_text(encoding="utf-8")

SCREENS = ["start", "scanning", "checked-in", "checked-out", "not-identified", "spoof",
           "already-checked-in", "front-desk", "guide-1", "guide-2", "guide-3", "help",
           "privacy", "flow-map", "camera-denied"]


@pytest.fixture
def client():
    import main
    with TestClient(main.app, base_url="https://testserver") as c:
        yield c


def test_kiosk_page_served_without_login(client):
    r = client.get("/kiosk", params={"entrance": "welcome"})
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert r.headers["cache-control"] == "no-store"
    for asset in ("/static/kiosk/kiosk.js", "/static/kiosk/kiosk.css", "/static/css/theme.css"):
        assert client.get(asset).status_code == 200, asset


def test_all_screens_present():
    found = set(re.findall(r'data-screen="([^"]+)"', HTML))
    assert set(SCREENS) <= found


def test_frames_never_stored_in_browser():
    code = "\n".join(l.split("//")[0] for l in JS.splitlines())  # ignore comments
    for api in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "caches.open"):
        assert api not in code, api
    # frame is sent as a 640x480 JPEG at quality 0.9, and the canvas is cleared afterwards
    assert "FRAME_W = 640, FRAME_H = 480, JPEG_QUALITY = 0.9" in JS
    assert '"image/jpeg", JPEG_QUALITY' in JS and "clearRect" in JS


def test_camera_requests_4_3_640x480():
    assert "width: { ideal: FRAME_W }, height: { ideal: FRAME_H }, aspectRatio: { ideal: 4 / 3 }" in JS


def test_preview_mode_makes_no_requests():
    # every fetch call sits in a function that returns early in preview mode
    funcs = re.split(r"\n  (?:async )?function ", JS)
    for body in funcs:
        if "fetch(" in body:
            assert "if (PREVIEW)" in body.split("fetch(")[0], body[:60]


def test_inactivity_timeout_and_failure_rule():
    assert "RESULT_TIMEOUT_S = 30" in JS and "FAILS_BEFORE_FRONT_DESK = 3" in JS
    for name in ("checked-in", "checked-out", "not-identified", "spoof", "already-checked-in", "front-desk"):
        tag = re.search(rf'<section[^>]*data-screen="{name}"[^>]*>', HTML).group(0)
        assert "data-result" in tag, name


def test_employee_screens_show_name_id_and_department():
    for name in ("checked-in", "already-checked-in", "checked-out"):
        section = HTML.split(f'data-screen="{name}"', 1)[1].split("</section>", 1)[0]
        for field in ("employee_id", "department"):
            assert f'data-bind="{field}"' in section, (name, field)
        assert 'data-bind="full_name"' in section or 'data-bind="checkout_title"' in section


def test_employee_data_inserted_as_text_not_html():
    assert ".textContent = v[key]" in JS
    # innerHTML is only used for fixed icons, never with data
    for line in JS.splitlines():
        if "innerHTML" in line:
            assert re.search(r"innerHTML = (UNLOCK_SVG|LOCK_SVG);", line), line


def test_palette_and_minimum_sizes():
    assert "--cream: #F3EEE3" in CSS and "--ink: #111111" in CSS and "--orange: #D9541E" in CSS
    assert "body.kiosk { font-size: 22px" in CSS
    sizes = [int(s) for s in re.findall(r"font-size:\s*(\d+)px", CSS)]
    assert min(sizes) >= 15  # only the cue strip and preview bar go below 20px
    big = re.findall(r"\.big-time[^{]*\{[^}]*font-size:\s*(\d+)px", CSS)
    assert big and min(int(b) for b in big) >= 36


def test_contextual_help_on_four_screens():
    """FR21: Start, Scanning, Checked-in and Check-out screens show short help text."""
    def section(name):
        return HTML.split(f'data-screen="{name}"', 1)[1].split("</section>", 1)[0]
    assert "Before you scan" in section("start")
    assert "Need help?" in section("scanning")
    assert "Need help?" in section("checked-in")
    assert "contact the administrator or front desk" in section("checked-out")


def test_front_desk_wording_is_neutral_at_both_doors():
    """Only the Welcome Door has a remote unlock, so no screen says who opens the door."""
    front = HTML.split('data-screen="front-desk"', 1)[1].split("</section>", 1)[0]
    assert "Ask the front desk to record your attendance." in front
    for claim in ("open the door", "let you in", "get in", "unlock the door"):
        assert claim not in HTML.lower(), claim


def test_guide_step_3_describes_what_the_screen_shows():
    step3 = HTML.split('data-screen="guide-3"', 1)[1].split("</section>", 1)[0]
    assert "Wait for the welcome message" in step3
    assert "confirmation that the door is unlocked" in step3
    assert "hear" not in step3.lower()


def test_no_em_dashes_in_ui():
    for text in (HTML, JS, CSS):
        assert chr(0x2014) not in text  # em dash
