# tests/test_admin_ui.py
# Task 7: rules for the admin portal page (the full flow is in tests/e2e_admin.py).
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
HTML = (STATIC / "admin" / "index.html").read_text(encoding="utf-8")
JS = (STATIC / "admin" / "admin.js").read_text(encoding="utf-8")
CSS = (STATIC / "admin" / "admin.css").read_text(encoding="utf-8")
CODE = "\n".join(l.split("//")[0] for l in JS.splitlines())  # JS without comments


@pytest.fixture
def client():
    import main
    with TestClient(main.app, base_url="https://testserver") as c:
        yield c


def test_admin_page_served_and_assets(client):
    r = client.get("/admin")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert r.headers["cache-control"] == "no-store"
    for asset in ("/static/admin/admin.js", "/static/admin/admin.css", "/static/css/theme.css"):
        assert client.get(asset).status_code == 200, asset


def test_reuses_shared_theme():
    assert 'href="/static/css/theme.css"' in HTML
    for hexcode in ("#F3EEE3", "#111111", "#B7410E"):
        assert hexcode.lower() not in CSS.lower(), "colours come from theme.css variables"


def test_all_admin_screens_present():
    views = set(re.findall(r'data-view="([^"]+)"', HTML))
    assert {"login", "history", "manual", "register", "employees", "dashboard"} <= views
    assert 'id="deleteDialog"' in HTML and 'id="manualDialog"' in HTML
    assert 'href="#/dashboard" data-nav="dashboard"' in HTML and "Coming in task 8" not in HTML


def test_dashboard_charts_accessible_and_no_cdn():
    dash = HTML.split('data-view="dashboard"')[1].split("</section>")[0]
    for chart in ("histChart", "lateChart", "deptChart"):
        assert f'id="{chart}"' in dash
    assert dash.count('class="chart-title"') == 3 and "Show data table" in dash and 'id="deptTable"' in dash
    assert 'id="sampleBadge"' in dash and "not for productivity or performance tracking" in dash
    assert '"aria-label"' in CODE and "createElementNS" in CODE   # SVG built in code with text alternatives
    assert "http" not in HTML.replace("http://www.w3.org", "") and "cdn" not in (HTML + JS).lower()


def test_history_columns():
    head = HTML.split('id="historyBody"')[0].rsplit("<thead>", 1)[1]
    cols = re.findall(r"<th>([^<]+)</th>", head)
    assert cols[:9] == ["Date", "Employee name", "Employee ID", "Department", "Entrance",
                        "Clock in", "Clock out", "Duration", "Status"]


def test_data_inserted_as_text_only():
    assert "innerHTML" not in CODE and "insertAdjacentHTML" not in CODE and "outerHTML" not in CODE
    assert "document.write" not in CODE


def test_no_photos_or_data_in_browser_storage():
    for api in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "caches.open", "FileReader"):
        assert api not in CODE, api
    assert CODE.count("URL.createObjectURL") == 1 and "URL.revokeObjectURL" in CODE


def test_401_sends_admin_to_login():
    assert "res.status === 401" in CODE and "sessionEnded()" in CODE


def test_no_live_timer():
    assert "setInterval" not in CODE
    for word in ("elapsed", "remaining"):
        assert word not in CODE.lower()


def test_export_uses_same_filters():
    assert "$(\"#exportBtn\").href = `/api/attendance/export.xlsx?${q}`" in CODE
    assert "/api/attendance?${q}" in CODE


def test_manual_entry_needs_reason_and_confirmation():
    assert "A reason is required" in CODE
    assert '$("#manualDialog").showModal()' in CODE and 'returnValue !== "confirm"' in CODE


def test_photo_upload_locked_until_both_checks():
    assert '$("#cConsent").checked && $("#cIdentity").checked' in CODE


def test_no_em_dashes():
    for text in (HTML, JS, CSS):
        assert chr(0x2014) not in text  # em dash
