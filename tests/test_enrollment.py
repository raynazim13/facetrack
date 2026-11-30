# tests/test_enrollment.py
# Task 3: enrollment with a mocked face engine (no models loaded).
# Test images are solid-colour PNGs; the colour tells the fake detector what to "find".
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import db_contains, login_as

from app.core import database
from app.core.database import get_db
from app.core.security import decrypt_embedding
from app.services import audit_service, enrollment
from app.services.face_recognizer import faceRecognizer

# colour value -> scenario
ONE_FACE_A, ONE_FACE_B, ONE_FACE_C = 10, 11, 12
NO_FACE, TWO_FACES, SMALL_FACE, BLURRY_FACE = 20, 30, 40, 50


def _emb(seed: int) -> np.ndarray:
    v = np.random.default_rng(seed).standard_normal(512).astype(np.float32)
    return v / np.linalg.norm(v)


def _face(seed, size=200, score=0.9):
    return SimpleNamespace(bbox=np.array([10, 10, 10 + size, 10 + size], dtype=np.float32),
                           det_score=score, embedding=_emb(seed) * 20)  # un-normalised, like InsightFace


def fake_detect(img):
    v = int(img[0, 0, 0])
    if v in (ONE_FACE_A, ONE_FACE_B, ONE_FACE_C):
        return [_face(v), _face(999, size=20, score=0.3)]  # plus a tiny unclear background face
    if v == TWO_FACES:
        return [_face(1), _face(2)]
    if v == SMALL_FACE:
        return [_face(3, size=40)]
    if v == BLURRY_FACE:
        return [_face(4, score=0.3)]
    return []


def png(value: int) -> bytes:
    ok, buf = cv2.imencode(".png", np.full((240, 320, 3), value, dtype=np.uint8))
    assert ok
    return buf.tobytes()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(enrollment, "_detect_faces", fake_detect)
    import main
    with TestClient(main.app, base_url="https://testserver") as c:
        login_as(c)  # admin routes need an admin session (task 5)
        yield c


def add_employee(client, emp_id="E100", **kw):
    body = {"employee_id": emp_id, "full_name": "Aisha Rahman", "department": "Finance",
            "work_email": "aisha@example.com", "role": "employee", **kw}
    return client.post("/api/employees", json=body)


def upload(client, emp_id="E100", front=ONE_FACE_A, left=None, right=None,
           consent=True, identity=True, method="post", front_name="front.png"):
    files = {}
    if front is not None:
        files["front"] = (front_name, png(front), "image/png")
    if left is not None:
        files["left"] = ("left.png", png(left), "image/png")
    if right is not None:
        files["right"] = ("right.png", png(right), "image/png")
    data = {"consent_confirmed": str(consent).lower(), "identity_checked": str(identity).lower()}
    return getattr(client, method)(f"/api/employees/{emp_id}/face", files=files, data=data)


def template_count():
    with get_db() as conn:
        return conn.execute("SELECT COUNT(*) FROM face_templates").fetchone()[0]


def employee_row(emp_id="E100"):
    with get_db() as conn:
        return dict(conn.execute("SELECT * FROM employees WHERE employee_id = ?", (emp_id,)).fetchone())


# Employee details ------------------------------------------------------------

def test_register_details(client):
    r = add_employee(client, "e100")
    assert r.status_code == 201
    assert r.json()["employee_id"] == "E100" and r.json()["face_status"] == "not_registered"
    listed = client.get("/api/employees").json()
    assert listed["total"] == 1 and listed["employees"][0]["department"] == "Finance"
    assert "Engineering" in listed["departments"]
    assert [a["action"] for a in audit_service.list_audit() if a["action"] != "login"] == ["register_employee"]


def test_register_details_validation(client):
    assert add_employee(client).status_code == 201
    dup = add_employee(client)
    assert dup.status_code == 409 and "employee_id" in dup.json()["fields"]
    bad = add_employee(client, "E101", department="Sales", work_email="not-an-email", role="boss", full_name=" ")
    assert bad.status_code == 422
    assert set(bad.json()["fields"]) == {"department", "work_email", "role", "full_name"}


# Consent and identity gating -------------------------------------------------

def test_face_upload_requires_consent_and_identity(client):
    add_employee(client)
    r = upload(client, consent=False, identity=False)
    assert r.status_code == 409 and "consent" in r.json()["detail"]
    r = upload(client, consent=True, identity=False)
    assert r.status_code == 409 and "identity" in r.json()["detail"]
    assert template_count() == 0
    # consent was recorded before the photos were looked at (DR8)
    row = employee_row()
    assert row["consent_status"] == "given" and row["consent_at"]
    assert row["face_status"] == "not_registered"


def test_unknown_employee(client):
    assert upload(client, "NOPE").status_code == 404


# Successful registration -----------------------------------------------------

def test_register_face_stores_only_encrypted_template(client, temp_db):
    add_employee(client)
    photo = png(ONE_FACE_A)
    r = upload(client, left=ONE_FACE_B, right=ONE_FACE_C)
    assert r.status_code == 200, r.json()
    assert [p["accepted"] for p in r.json()["photos"]] == [True, True, True]

    row = employee_row()
    assert row["face_status"] == "registered" and row["identity_checked"] == 1
    assert row["identity_checked_by"] == 1  # the admin's user id
    assert template_count() == 1

    # Only the database exists in the data folder: no photo files, no FAISS file
    assert [p.name for p in temp_db.parent.iterdir() if p.name != "test.db"] == []
    # Photo bytes are nowhere in the database file
    assert not db_contains(photo, temp_db)

    # The stored template is the normalised mean of the three photos, and is encrypted
    with get_db() as conn:
        blob = bytes(conn.execute("SELECT embedding FROM face_templates").fetchone()[0])
    expected = np.mean([_emb(ONE_FACE_A), _emb(ONE_FACE_B), _emb(ONE_FACE_C)], axis=0)
    expected /= np.linalg.norm(expected)
    assert expected.astype(np.float32).tobytes() not in blob
    assert np.allclose(decrypt_embedding(blob), expected, atol=1e-6)

    actions = [a["action"] for a in audit_service.list_audit() if a["action"] != "login"]
    assert actions == ["register_employee", "register_employee"]


def test_registered_face_is_recognised(client):
    add_employee(client)
    upload(client)
    match = faceRecognizer.identify(_emb(ONE_FACE_A))
    assert match["matched"] and match["employee_id"] == "E100"
    assert match["full_name"] == "Aisha Rahman" and match["department"] == "Finance"
    assert not faceRecognizer.identify(_emb(12345))["matched"]  # a stranger


# Rejected photos -------------------------------------------------------------

@pytest.mark.parametrize("value,reason_word", [
    (NO_FACE, "No face"), (TWO_FACES, "More than one"),
    (SMALL_FACE, "too small"), (BLURRY_FACE, "unclear"),
])
def test_bad_front_photo_rejected(client, value, reason_word):
    add_employee(client)
    r = upload(client, front=value)
    assert r.status_code == 422
    [photo] = r.json()["photos"]
    assert not photo["accepted"] and reason_word in photo["reason"]
    assert template_count() == 0 and employee_row()["face_status"] == "not_registered"


def test_one_bad_side_photo_rejects_all(client):
    add_employee(client)
    r = upload(client, left=ONE_FACE_B, right=TWO_FACES)
    assert r.status_code == 422
    assert [p["accepted"] for p in r.json()["photos"]] == [True, True, False]
    assert template_count() == 0


def test_front_photo_required(client):
    add_employee(client)
    r = upload(client, front=None, left=ONE_FACE_B)
    assert r.status_code == 422 and "front" in r.json()["detail"]


def test_wrong_file_type_rejected(client):
    add_employee(client)
    r = upload(client, front_name="front.gif")
    assert r.status_code == 422 and "JPEG or PNG" in r.json()["photos"][0]["reason"]


# Replace and delete ----------------------------------------------------------

def test_replace_face(client):
    add_employee(client)
    upload(client)
    again = upload(client, front=ONE_FACE_B)
    assert again.status_code == 409 and "Replace" in again.json()["detail"]

    r = upload(client, front=ONE_FACE_B, method="put")
    assert r.status_code == 200
    assert template_count() == 1  # still one active template (DR7)
    assert faceRecognizer.identify(_emb(ONE_FACE_B))["employee_id"] == "E100"
    assert not faceRecognizer.identify(_emb(ONE_FACE_A))["matched"]  # old face no longer matches
    assert audit_service.list_audit()[0]["action"] == "replace_face_data"


def test_replace_without_existing_face(client):
    add_employee(client)
    assert upload(client, method="put").status_code == 409


def test_delete_face(client):
    add_employee(client)
    upload(client)
    r = client.request("DELETE", "/api/employees/E100/face", json={"reason": "Left the company"})
    assert r.status_code == 200 and r.json()["face_status"] == "not_registered"
    assert template_count() == 0
    row = employee_row()
    assert row["consent_status"] == "not_given" and row["identity_checked"] == 0
    assert not faceRecognizer.identify(_emb(ONE_FACE_A))["matched"]
    entry = audit_service.list_audit()[0]
    assert entry["action"] == "delete_face_data" and entry["reason"] == "Left the company"
    assert client.request("DELETE", "/api/employees/E100/face").status_code == 409
    # re-registering needs fresh consent
    assert upload(client, consent=False, identity=False).status_code == 409


def test_delete_face_consent_withdrawn(client):
    add_employee(client)
    upload(client)
    client.request("DELETE", "/api/employees/E100/face", json={"consent_withdrawn": True})
    assert employee_row()["consent_status"] == "withdrawn"
    assert audit_service.list_audit()[0]["reason"] == "Consent withdrawn"


# Legacy data and disabled senior features ------------------------------------

def test_legacy_face_data_purged(temp_db):
    from app.core.config import settings
    with get_db() as conn:
        conn.execute("CREATE TABLE persons (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE enrollment_images (id INTEGER PRIMARY KEY, image_path TEXT)")
        blob = database.TYPES[database.dialect()]["BLOB"]
        conn.execute(f"CREATE TABLE embedding_sessions (id INTEGER PRIMARY KEY, vector_blob {blob})")
    folder = settings.enrollment_dir / "261113_E1"
    folder.mkdir(parents=True)
    (folder / "E1_1.jpg").write_bytes(b"photo")
    settings.index_path.write_bytes(b"index")

    enrollment.purge_legacy_face_data()

    with get_db() as conn:
        names = database.table_names(conn)
    assert not names & {"persons", "enrollment_images", "embedding_sessions"}
    assert not settings.enrollment_dir.exists() and not settings.index_path.exists()


def test_auto_capture_and_cleanup_not_used():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    main_src = (root / "main.py").read_text(encoding="utf-8")
    assert "cleanupScheduler.start" not in main_src
    assert "enroll.router" not in main_src and "camera.router" not in main_src
    stream = root / "app/scripts/camera_stream.py"   # legacy file, not in the public repo
    if stream.exists():
        code_lines = [l for l in stream.read_text(encoding="utf-8").splitlines() if not l.strip().startswith("#")]
        assert not any("try_capture(" in l or "import autoCaptureService" in l for l in code_lines)


def test_similarity_threshold_respected(client):
    from app.services.settings_service import update_setting
    add_employee(client)
    upload(client)
    near = _emb(ONE_FACE_A) + 0.08 * _emb(7)  # similar but not identical
    assert faceRecognizer.identify(near)["matched"]
    update_setting("similarity_threshold", 0.999)
    assert not faceRecognizer.identify(near)["matched"]
