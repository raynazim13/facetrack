# tests/test_hybrid_docker.py
# Hybrid split checks against the running Docker stack (docker compose up -d):
# real PostgreSQL in each zone, real networks, real TLS between the APIs.
# Skipped when office-api and cloud-api are not running and healthy.
# Each run uses a fresh test employee (HYBTEST-xxxx), deactivated at the end.
# The face engine is not used: a check-in is recorded through the office service code inside
# office-api, and a face template is made from a stand-in detector, as no real faces exist.
import json
import secrets
import ssl
import subprocess
import time
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from app.core import timeutil
from app.services.sync_contract import COMMAND_FIELDS, EVENT_FIELDS

ROOT = Path(__file__).resolve().parent.parent
CLOUD = "https://localhost:8443"
OFFICE_DB = ("office-db", "facetrack_office")
CLOUD_DB = ("cloud-db", "facetrack_cloud")
CERT = ROOT / "certs" / "dev-cert.pem"
TLS = ssl.create_default_context(cafile=str(CERT)) if CERT.exists() else None  # a fresh clone has no cert yet


def _run(*args, check=True, timeout=120) -> str:
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, cwd=ROOT)
    if check and r.returncode != 0:
        raise AssertionError(f"{' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def _healthy(name: str) -> bool:
    try:
        return _run("docker", "inspect", "-f", "{{.State.Health.Status}}", name, check=False) == "healthy"
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not (_healthy("office-api") and _healthy("cloud-api")),
                                reason="Docker stack not running (docker compose up -d)")


def psql(db: tuple[str, str], sql: str) -> list[str]:
    out = _run("docker", "exec", db[0], "psql", "-U", "facetrack", "-d", db[1], "-tAc", sql)
    return [line for line in out.splitlines() if line.strip()]


def office_python(code: str) -> str:
    """Run Python inside office-api (office zone settings, office-db over TLS)."""
    return _run("docker", "exec", "office-api", "python", "-c", code, timeout=180)


def wait_for(check, seconds=60, what="condition"):
    end = time.time() + seconds
    while time.time() < end:
        value = check()
        if value:
            return value
        time.sleep(1)
    raise AssertionError(f"timed out waiting for {what}")


def env_value(key: str, default: str = "") -> str:
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip()
    return default


@pytest.fixture(scope="module")
def cloud():
    c = httpx.Client(base_url=CLOUD, verify=TLS, timeout=30)
    r = c.post("/api/auth/login", json={"username": "admin",
                                        "password": env_value("ADMIN_PASSWORD", "facetrack-demo")})
    assert r.status_code == 200, r.text
    yield c
    c.close()


@pytest.fixture(scope="module")
def employee(cloud):
    emp = "HYBTEST-" + secrets.token_hex(2).upper()
    r = cloud.post("/api/employees", json={"employee_id": emp, "full_name": "Hybrid Test Person",
                                           "department": "Operations", "role": "employee"})
    assert r.status_code == 201, r.text
    wait_for(lambda: psql(OFFICE_DB, f"SELECT 1 FROM employees WHERE employee_id = '{emp}'"),
             what="employee copy in office-db")
    yield emp
    cloud.request("DELETE", f"/api/employees/{emp}", json={"reason": "Hybrid Docker test finished"})


def _wait_cloud_healthy():
    wait_for(lambda: _healthy("cloud-api"), 120, "cloud-api healthy")


# ── Schema and networks ──────────────────────────────────────────────────────

def test_cloud_db_has_no_embedding_or_photo_columns():
    tables = psql(CLOUD_DB, "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
    assert "face_templates" not in tables and "employees" in tables and "attendance" in tables
    cols = psql(CLOUD_DB, "SELECT table_name || '.' || column_name || ':' || data_type "
                          "FROM information_schema.columns WHERE table_schema = 'public'")
    for col in cols:
        name, typ = col.split(":")
        assert not any(w in name.lower() for w in ("embedding", "photo", "image", "template", "frame")), col
        assert typ != "bytea", col
    # and the office does keep the encrypted templates
    assert psql(OFFICE_DB, "SELECT data_type FROM information_schema.columns "
                           "WHERE table_name = 'face_templates' AND column_name = 'embedding'") == ["bytea"]


def test_cloud_containers_cannot_reach_office_db():
    probe = ("import socket\ntry:\n socket.create_connection(('office-db', 5432), timeout=3); print('reachable')\n"
             "except Exception as e: print('blocked', type(e).__name__)")
    assert _run("docker", "exec", "cloud-api", "python", "-c", probe).startswith("blocked")
    for name in ("cloud-db", "cloud-backup"):
        out = _run("docker", "exec", name, "bash", "-c",
                   "timeout 3 bash -c '</dev/tcp/office-db/5432' 2>/dev/null && echo reachable || echo blocked")
        assert out == "blocked", name
    # cloud containers are not even on the office network
    members = _run("docker", "network", "inspect", "-f", "{{range .Containers}}{{.Name}} {{end}}",
                   "facetrack-edge-net").split()
    assert sorted(members) == ["office-api", "office-backup", "office-db"]
    link = _run("docker", "network", "inspect", "-f", "{{range .Containers}}{{.Name}} {{end}}",
                "facetrack-link-net").split()
    assert sorted(link) == ["cloud-api", "office-api"]


def test_cloud_api_has_no_fernet_key_or_models():
    env = _run("docker", "exec", "cloud-api", "env")
    assert "FERNET_KEY" not in env
    assert _run("docker", "exec", "cloud-api", "sh", "-c", "ls /app/models 2>/dev/null | wc -l") == "0"


# ── Sync ─────────────────────────────────────────────────────────────────────

def test_check_in_while_cloud_down_arrives_exactly_once(cloud, employee):
    _run("docker", "compose", "stop", "cloud-api", timeout=120)
    try:
        state = office_python(
            "from app.services.attendance_service import record_identified_scan as r\n"
            f"print(r('{employee}', 'Welcome Door')['state'])").splitlines()[-1]
        assert state == "checked_in"   # recorded and door unlocked with the cloud down
        time.sleep(4)                  # the worker has tried at least once
        pending = psql(OFFICE_DB, "SELECT payload FROM outbox WHERE sent_at IS NULL "
                                  f"AND payload LIKE '%{employee}%checked_in%'")
        assert len(pending) == 1
        assert not psql(CLOUD_DB, f"SELECT 1 FROM attendance WHERE employee_id = '{employee}'")
    finally:
        _run("docker", "compose", "start", "cloud-api", timeout=120)
    _wait_cloud_healthy()
    today = timeutil.today().isoformat()
    rows = wait_for(lambda: psql(CLOUD_DB, "SELECT clock_in FROM attendance "
                                           f"WHERE employee_id = '{employee}' AND date = '{today}'"),
                    90, "check-in in cloud-db")
    assert len(rows) == 1
    event = json.loads(pending[0])
    # a resend of the same event (lost acknowledgement) changes nothing
    r = httpx.post(f"{CLOUD}/internal/events", json={"events": [event]},
                   headers={"Authorization": f"Bearer {env_value('SYNC_SERVICE_TOKEN')}"},
                   verify=TLS)
    assert r.status_code == 200 and r.json()["accepted"] == [event["event_id"]]
    assert len(psql(CLOUD_DB, f"SELECT 1 FROM attendance WHERE employee_id = '{employee}'")) == 1
    assert psql(CLOUD_DB, f"SELECT count(*) FROM sync_inbox WHERE event_id = '{event['event_id']}'") == ["1"]
    wait_for(lambda: not psql(OFFICE_DB, f"SELECT 1 FROM outbox WHERE event_id = '{event['event_id']}' "
                                         "AND sent_at IS NULL"), 30, "outbox marked sent")


def test_manual_entry_syncs_to_office_store(cloud, employee):
    day = (timeutil.today() - timedelta(days=1)).isoformat()
    r = cloud.post("/api/attendance/manual", json={"employee_id": employee, "date": day, "clock_in": "08:40",
                                                   "clock_out": "17:50", "entrance": "second",
                                                   "reason": "Hybrid test: front desk entry"})
    assert r.status_code == 200, r.text
    row = wait_for(lambda: psql(OFFICE_DB, "SELECT entrance_id || '|' || clock_in || '|' || clock_out || '|' "
                                           "|| status || '|' || manual_reason FROM attendance "
                                           f"WHERE employee_id = '{employee}' AND date = '{day}'"),
                   30, "manual entry in office-db")
    assert row == [f"Second Door|{day}T08:40:00+08:00|{day}T17:50:00+08:00|Manually entered|"
                   "Entered in the admin portal"]
    # the reason itself never left the cloud
    assert not psql(OFFICE_DB, "SELECT 1 FROM attendance WHERE manual_reason LIKE '%Hybrid test%'")


def test_face_delete_command_end_to_end(cloud, employee):
    # Enrol through the office code path (consent confirmed with the cloud, template encrypted
    # in office-db, face_registered reported). A stand-in detector replaces InsightFace.
    office_python(
        "import types, cv2, numpy as np\n"
        "from app.services import enrollment, sync_office\n"
        "from app.controller.employees import _confirm_consent_with_cloud\n"
        "enrollment._detect_faces = lambda img: [types.SimpleNamespace(bbox=np.array([0., 0., 200., 200.]), "
        "det_score=0.9, embedding=np.random.default_rng(7).standard_normal(512))]\n"
        f"_confirm_consent_with_cloud('{employee}', 1, True, True)\n"
        "png = cv2.imencode('.png', np.full((240, 320, 3), 128, np.uint8))[1].tobytes()\n"
        f"enrollment.register_face('{employee}', {{'front': ('front.png', png)}}, 1)\n"
        "sync_office.flush()\n")
    assert psql(OFFICE_DB, f"SELECT count(*) FROM face_templates WHERE employee_id = '{employee}'") == ["1"]
    wait_for(lambda: psql(CLOUD_DB, f"SELECT 1 FROM employees WHERE employee_id = '{employee}' "
                                    "AND face_status = 'registered'"), 30, "face_registered in cloud")

    r = cloud.request("DELETE", f"/api/employees/{employee}/face", json={"reason": "Hybrid test delete"})
    assert r.status_code == 200, r.text
    wait_for(lambda: psql(OFFICE_DB, f"SELECT count(*) FROM face_templates WHERE employee_id = '{employee}'")
             == ["0"], 30, "template deleted in office-db")
    wait_for(lambda: psql(CLOUD_DB, "SELECT 1 FROM sync_inbox WHERE payload LIKE "
                                    f"'%{employee}%face_deleted%'"), 30, "face_deleted reported to cloud")
    assert psql(CLOUD_DB, f"SELECT face_status FROM employees WHERE employee_id = '{employee}'") == ["not_registered"]


def test_crossing_payloads_match_the_allow_list():
    events = [json.loads(p) for p in psql(CLOUD_DB, "SELECT payload FROM sync_inbox")]
    events += [json.loads(p) for p in psql(OFFICE_DB, "SELECT payload FROM outbox")]
    assert events
    for e in events:
        assert set(e) == EVENT_FIELDS, e
    commands = [json.loads(p) for p in psql(CLOUD_DB, "SELECT payload FROM commands")]
    assert commands
    for c in commands:
        assert set(c) == COMMAND_FIELDS[c["type"]], c
