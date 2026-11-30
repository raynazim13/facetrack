# tests/test_hybrid.py
# Hybrid split (docs/HYBRID_DESIGN.md), in one process: an office app and a cloud app, each
# with its own database, joined by a fake link that can be cut to simulate a cloud outage.
# The face engine is faked as in test_kiosk.py and test_enrollment.py.
# The Docker-level checks (networks, real PostgreSQL) are in test_hybrid_docker.py.
import json
from contextlib import contextmanager

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core import database
from app.core.config import settings
from app.core.database import get_db
from app.services import auth_service, cloud_client, enrollment, sync_office
from app.services.face_recognizer import faceRecognizer
from app.services.sync_contract import COMMAND_FIELDS, EVENT_FIELDS, ContractError, check_event
from conftest import ON_POSTGRES, login_as
from test_enrollment import ONE_FACE_A, fake_detect, png
from test_kiosk import KNOWN, SPOOF, clock, engine, scan  # noqa: F401  (fixtures)

pytestmark = pytest.mark.skipif(ON_POSTGRES, reason="needs two databases; the Docker test covers PostgreSQL")

TOKEN = "test-service-token-0123456789"


class Zones:
    """Two zones in one process. use(zone) points the settings at that zone's database."""

    def __init__(self, tmp_path):
        self.db = {"office": tmp_path / "office.db", "cloud": tmp_path / "cloud.db"}
        self.cloud_down = False
        self.crossed: list[tuple[str, str, object]] = []   # (method, path, json body) office -> cloud
        self.responses: list[tuple[str, object]] = []      # (path, json body) cloud -> office
        self._stack = []
        import main
        self.cloud = TestClient(main.create_app("cloud"), base_url="https://testserver")
        self.office = TestClient(main.create_app("office"), base_url="https://testserver")

    @contextmanager
    def use(self, zone):
        self._stack.append((settings.facetrack_role, settings.db_path))
        settings.facetrack_role, settings.db_path = zone, self.db[zone]
        try:
            database.init_db()
            yield
        finally:
            settings.facetrack_role, settings.db_path = self._stack.pop()

    def handle(self, request: httpx.Request) -> httpx.Response:
        """The link between the zones. Records every body that crosses."""
        if self.cloud_down:
            raise httpx.ConnectError("cloud is down", request=request)
        body = json.loads(request.content) if request.content else None
        self.crossed.append((request.method, request.url.path, body))
        with self.use("cloud"):
            r = self.cloud.request(request.method, request.url.path, params=request.url.params,
                                   content=request.content, headers=dict(request.headers))
        self.responses.append((request.url.path, r.json() if r.content else None))
        return httpx.Response(r.status_code, content=r.content, headers={"content-type": "application/json"})

    def sync(self):
        with self.use("office"):
            return sync_office.run_once()

    def rows(self, zone, sql, params=()):
        with self.use(zone):
            with get_db() as conn:
                return [dict(r) for r in conn.execute(sql, params).fetchall()]


@pytest.fixture
def zones(tmp_path, monkeypatch, clock):  # noqa: F811
    monkeypatch.setattr(settings, "sync_service_token", TOKEN)
    monkeypatch.setattr(settings, "sync_worker_enabled", False)
    monkeypatch.setattr(enrollment, "_detect_faces", fake_detect)
    z = Zones(tmp_path)
    monkeypatch.setattr(cloud_client, "transport", httpx.MockTransport(z.handle))
    with z.use("cloud"):
        login_as(z.cloud)
    # the login cookie is host-wide, so the browser also sends it to office-api
    z.office.cookies.set(auth_service.SESSION_COOKIE, z.cloud.cookies.get(auth_service.SESSION_COOKIE))
    faceRecognizer._loaded = False
    yield z
    faceRecognizer._loaded = False


def add_employee(z, emp_id="E1", name="Aisha Rahman"):
    with z.use("cloud"):
        r = z.cloud.post("/api/employees", json={"employee_id": emp_id, "full_name": name,
                                                  "department": "Finance", "role": "employee"})
    assert r.status_code == 201, r.json()
    z.sync()


def register_face(z, emp_id="E1", method="post"):
    with z.use("office"):
        return getattr(z.office, method)(f"/api/employees/{emp_id}/face",
                                         files={"front": ("front.png", png(ONE_FACE_A), "image/png")},
                                         data={"consent_confirmed": "true", "identity_checked": "true"})


def enrolled(z, monkeypatch, emp_id="E1"):
    """An employee registered through the hybrid flow whose face the fake kiosk engine knows."""
    add_employee(z, emp_id)
    import test_enrollment
    import test_kiosk
    # make the enrolment photo produce the kiosk's KNOWN embedding
    monkeypatch.setattr(test_enrollment, "_emb", lambda seed: test_kiosk._emb(KNOWN) if seed == ONE_FACE_A
                        else test_kiosk._emb(seed))
    r = register_face(z, emp_id)
    assert r.status_code == 200, r.json()


# ── Schema ───────────────────────────────────────────────────────────────────

BIOMETRIC = ("embedding", "photo", "image", "template", "frame")


def test_cloud_schema_has_no_biometric_tables_or_columns(zones):
    with zones.use("cloud"):
        with get_db() as conn:
            tables = database.table_names(conn)
            columns = {t: database.column_types(conn, t) for t in tables}
    assert "face_templates" not in tables and "scan_log" not in tables
    for t, cols in columns.items():
        for col in cols:
            assert not any(word in col.lower() for word in BIOMETRIC), (t, col)
    assert all("BLOB" not in typ and "BYTEA" not in typ for cols in columns.values() for typ in cols.values())


def test_office_schema_has_no_accounts_or_audit(zones):
    with zones.use("office"):
        with get_db() as conn:
            tables = database.table_names(conn)
    assert "face_templates" in tables and "outbox" in tables
    assert not {"users", "revoked_tokens", "audit_log", "commands", "sync_inbox"} & tables


def test_routes_per_zone(zones):
    with zones.use("cloud"):
        assert zones.cloud.post("/api/kiosk/scan").status_code == 404
        r = zones.cloud.post("/api/employees/E1/face", files={"front": ("f.png", png(ONE_FACE_A), "image/png")})
        assert r.status_code == 405   # only DELETE exists on the cloud; photos are never accepted there
        assert zones.cloud.post("/internal/events", json={"events": []}).status_code == 401  # service token
    with zones.use("office"):
        assert zones.office.get("/api/attendance").status_code == 404
        assert zones.office.post("/api/auth/login", json={"username": "a", "password": "b"}).status_code == 404


# ── Registration flow: details in the cloud, photos in the office ────────────

def test_registration_flow_keeps_photos_in_office(zones):
    add_employee(zones)
    assert zones.rows("office", "SELECT full_name, face_status FROM employees") == [
        {"full_name": "Aisha Rahman", "face_status": "not_registered"}]
    r = register_face(zones)
    assert r.status_code == 200, r.json()
    assert len(zones.rows("office", "SELECT * FROM face_templates")) == 1
    # the office reported face_registered at once (flush), and recorded consent in the cloud
    [emp] = zones.rows("cloud", "SELECT face_status, consent_status, identity_checked FROM employees")
    assert emp == {"face_status": "registered", "consent_status": "given", "identity_checked": 1}
    actions = [r["action"] for r in zones.rows("cloud", "SELECT action FROM audit_log ORDER BY id")]
    assert actions[-1] == "register_employee"
    # nothing that crossed had photo bytes or embeddings in it
    blob = json.dumps(zones.crossed) + json.dumps(zones.responses)
    assert "PNG" not in blob and "embedding" not in blob


def test_office_face_upload_needs_a_valid_admin_token(zones):
    add_employee(zones)
    zones.office.cookies.clear()
    assert register_face(zones).status_code == 401
    zones.office.cookies.set(auth_service.SESSION_COOKIE, "not-a-jwt")
    assert register_face(zones).status_code == 401
    # a real token that was logged out in the cloud is refused by the office too
    token = zones.cloud.cookies.get(auth_service.SESSION_COOKIE)
    with zones.use("cloud"):
        zones.cloud.post("/api/auth/logout")
    zones.office.cookies.set(auth_service.SESSION_COOKIE, token)
    assert register_face(zones).status_code == 401
    assert zones.rows("office", "SELECT * FROM face_templates") == []


def test_office_face_upload_fails_closed_when_cloud_is_down(zones):
    add_employee(zones)
    zones.cloud_down = True
    r = register_face(zones)
    assert r.status_code == 503
    assert zones.rows("office", "SELECT * FROM face_templates") == []


# ── Office to cloud: outbox, exactly once ────────────────────────────────────

def test_check_in_works_while_cloud_is_down_and_arrives_exactly_once(zones, engine, monkeypatch, clock):  # noqa: F811
    enrolled(zones, monkeypatch)
    zones.cloud_down = True
    with zones.use("office"):
        faceRecognizer.reload()
        r = scan(zones.office)
    assert r.status_code == 200 and r.json()["state"] == "checked_in" and r.json()["door_unlocked"] is True
    assert zones.sync()["cloud"].startswith("down")
    [pending] = zones.rows("office", "SELECT * FROM outbox WHERE sent_at IS NULL")
    assert pending["attempts"] == 1 and pending["last_error"]
    assert zones.rows("cloud", "SELECT * FROM attendance") == []

    zones.cloud_down = False
    with zones.use("office"):
        assert sync_office.push(force=True) == 1
    [att] = zones.rows("cloud", "SELECT employee_id, entrance_id, clock_in, source FROM attendance")
    assert att == {"employee_id": "E1", "entrance_id": "Welcome Door",
                   "clock_in": "2026-11-13T08:55:00+08:00", "source": "face"}

    # the same event sent again (for example a lost acknowledgement) changes nothing
    event = json.loads(pending["payload"])
    with zones.use("cloud"):
        r = zones.cloud.post("/internal/events", json={"events": [event, event]},
                             headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.json()["accepted"] == [event["event_id"]] * 2
    assert len(zones.rows("cloud", "SELECT * FROM attendance")) == 1
    assert len(zones.rows("cloud", "SELECT * FROM sync_inbox WHERE event_id = ?", (event["event_id"],))) == 1


def test_check_out_and_spoof_reach_the_cloud(zones, engine, monkeypatch, clock):  # noqa: F811
    from datetime import timedelta
    enrolled(zones, monkeypatch)
    with zones.use("office"):
        faceRecognizer.reload()
        scan(zones.office)
        clock.t += timedelta(hours=9, minutes=5)
        token = scan(zones.office).json()["scan_token"]
        r = zones.office.post("/api/kiosk/checkout", json={"employee_id": "E1", "scan_token": token})
        assert r.json()["state"] == "checked_out"
        assert scan(zones.office, value=SPOOF).json()["state"] == "spoof_detected"
    zones.sync()
    [att] = zones.rows("cloud", "SELECT clock_out, status FROM attendance")
    assert att == {"clock_out": "2026-11-13T18:00:00+08:00", "status": "Complete"}
    spoof = zones.rows("cloud", "SELECT target FROM audit_log WHERE action = 'spoof_attempt'")
    assert spoof == [{"target": "Welcome Door"}]


def test_crossing_payloads_match_the_allow_list_exactly(zones, engine, monkeypatch, clock):  # noqa: F811
    enrolled(zones, monkeypatch)
    with zones.use("office"):
        faceRecognizer.reload()
        scan(zones.office)
        scan(zones.office, value=SPOOF)
    with zones.use("cloud"):
        zones.cloud.post("/api/attendance/manual", json={"employee_id": "E1", "date": "2026-11-12",
                                                         "clock_in": "09:00", "clock_out": "18:00",
                                                         "entrance": "welcome", "reason": "Forgot card"})
        zones.cloud.request("DELETE", "/api/employees/E1/face", json={"reason": "test"})
    zones.sync()
    zones.sync()
    events = [e for m, p, b in zones.crossed if p == "/internal/events" for e in b["events"]]
    assert {e["status"] for e in events} >= {"face_registered", "checked_in", "spoof_detected", "face_deleted"}
    for e in events:
        assert set(e) == EVENT_FIELDS
    commands = [c["command"] for p, b in zones.responses if p == "/internal/commands" for c in b["commands"]]
    assert {c["type"] for c in commands} == {"employee_upsert", "manual_entry", "face_delete"}
    for c in commands:
        assert set(c) == COMMAND_FIELDS[c["type"]]
    # the manual entry reason stays in the cloud
    assert "Forgot card" not in json.dumps(zones.responses)
    # every other request body is on its allow-list too
    for method, path, body in zones.crossed:
        if path.endswith("/consent"):
            assert set(body) == {"employee_id", "consent_confirmed", "identity_checked", "actor_admin_id"}
        elif path == "/internal/auth/check":
            assert set(body) == {"token"}
        else:
            assert path in ("/internal/events", "/internal/commands"), path


def test_cloud_refuses_anything_off_the_allow_list(zones):
    good = {"event_id": "x1", "employee_id": None, "timestamp": "2026-11-13T09:00:00+08:00",
            "direction": None, "entrance": "Welcome Door", "status": "spoof_detected", "actor_admin_id": None}
    check_event(good)
    for bad in ({**good, "embedding": [0.1] * 512}, {**good, "photo": "abc"}, {**good, "score": 0.9},
                {k: v for k, v in good.items() if k != "entrance"}, {**good, "status": "something_else"}):
        with pytest.raises(ContractError):
            check_event(bad)
        with zones.use("cloud"):
            r = zones.cloud.post("/internal/events", json={"events": [bad]},
                                 headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 422
    with zones.use("cloud"):
        r = zones.cloud.post("/internal/employees/E1/consent", headers={"Authorization": f"Bearer {TOKEN}"},
                             json={"employee_id": "E1", "consent_confirmed": True, "identity_checked": True,
                                   "actor_admin_id": 1, "photo": "abc"})
    assert r.status_code == 422
    assert zones.rows("cloud", "SELECT * FROM sync_inbox") == []


# ── Cloud to office: commands ────────────────────────────────────────────────

def test_manual_entry_syncs_to_the_office_store(zones, engine, monkeypatch, clock):  # noqa: F811
    enrolled(zones, monkeypatch)
    with zones.use("cloud"):
        r = zones.cloud.post("/api/attendance/manual", json={
            "employee_id": "E1", "date": "2026-11-13", "clock_in": "08:30", "entrance": "second",
            "reason": "Front desk check-in, camera fault"})
    assert r.status_code == 200, r.json()
    zones.sync()
    [row] = zones.rows("office", "SELECT date, entrance_id, clock_in, clock_out, status, manual_reason "
                                 "FROM attendance")
    assert row == {"date": "2026-11-13", "entrance_id": "Second Door", "clock_in": "2026-11-13T08:30:00+08:00",
                   "clock_out": None, "status": "Manually entered", "manual_reason": "Entered in the admin portal"}
    # the kiosk now knows the employee is checked in: no second clock-in
    with zones.use("office"):
        faceRecognizer.reload()
        b = scan(zones.office).json()
    assert b["state"] == "already_checked_in" and b["clock_in"] == "2026-11-13T08:30:00+08:00"
    # applying the same commands again changes nothing
    with zones.use("office"):
        with get_db() as conn:
            conn.execute("DELETE FROM sync_state")
    assert zones.sync()["applied"] == 0


def test_face_delete_command_end_to_end(zones, engine, monkeypatch, clock):  # noqa: F811
    enrolled(zones, monkeypatch)
    with zones.use("cloud"):
        r = zones.cloud.request("DELETE", "/api/employees/E1/face",
                                json={"reason": "Consent withdrawn", "consent_withdrawn": True})
    assert r.status_code == 200 and r.json()["face_status"] == "not_registered"
    assert len(zones.rows("office", "SELECT * FROM face_templates")) == 1   # not yet applied
    zones.sync()   # office pulls face_delete, deletes the template, reports face_deleted
    assert zones.rows("office", "SELECT * FROM face_templates") == []
    assert zones.rows("office", "SELECT face_status, consent_status FROM employees") == [
        {"face_status": "not_registered", "consent_status": "withdrawn"}]
    zones.sync()
    statuses = [json.loads(r["payload"])["status"] for r in zones.rows("cloud", "SELECT payload FROM sync_inbox")]
    assert statuses[-1] == "face_deleted"
    with zones.use("office"):
        faceRecognizer.reload()
        assert scan(zones.office).json()["state"] == "not_identified"
    assert zones.rows("cloud", "SELECT action FROM audit_log WHERE action = 'delete_face_data'") == [
        {"action": "delete_face_data"}]


def test_deactivate_employee_removes_office_copy_and_face(zones, engine, monkeypatch, clock):  # noqa: F811
    enrolled(zones, monkeypatch)
    with zones.use("cloud"):
        assert zones.cloud.request("DELETE", "/api/employees/E1").status_code == 200
        assert zones.cloud.get("/api/employees").json()["total"] == 0
    zones.sync()
    assert zones.rows("office", "SELECT * FROM face_templates") == []
    [emp] = zones.rows("office", "SELECT deleted_at FROM employees")
    assert emp["deleted_at"] is not None


def test_commands_carry_nothing_biometric(zones, monkeypatch):
    add_employee(zones)
    register_face(zones)
    for row in zones.rows("cloud", "SELECT payload FROM commands"):
        cmd = json.loads(row["payload"])
        assert set(cmd) == COMMAND_FIELDS[cmd["type"]]
