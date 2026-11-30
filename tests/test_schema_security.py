# tests/test_schema_security.py
# Task 2: data model, encryption at rest, .env generation and the audit log.

import numpy as np
import pytest
from pathlib import Path
from cryptography.fernet import Fernet

from app.core import config
from app.core.config import settings
from app.core.database import IntegrityError, column_types, get_db, now_iso, table_names
from app.core.security import (
    decrypt_embedding, encrypt_embedding, hash_password, verify_password,
)
from app.services import audit_service
from app.services.face_templates import delete_template, load_all_templates, save_template


def _add_employee(conn, emp_id="E001", **overrides):
    row = dict(employee_id=emp_id, full_name="Test Person", department="Engineering",
               work_email="test@example.com", created_at=now_iso())
    row.update(overrides)
    cols = ", ".join(row)
    conn.execute(f"INSERT INTO employees ({cols}) VALUES ({', '.join('?' * len(row))})",
                 list(row.values()))


def _vec(seed=0):
    v = np.random.default_rng(seed).standard_normal(512).astype(np.float32)
    return v / np.linalg.norm(v)


# Schema ---------------------------------------------------------------------

def test_all_tables_exist():
    with get_db() as conn:
        names = table_names(conn)
    for t in ["users", "employees", "face_templates", "attendance", "scan_log",
              "door_events", "audit_log", "app_settings"]:
        assert t in names


def test_no_image_columns_anywhere():
    """NFR3/NFR4: no table in the FaceTrack schema has a place to keep a photo or frame."""
    with get_db() as conn:
        tables = sorted(table_names(conn))
        for t in tables:
            cols = list(column_types(conn, t))
            assert not any("image" in c or "photo" in c or "frame" in c for c in cols), (t, cols)


def test_attendance_has_no_department_column():
    with get_db() as conn:
        cols = list(column_types(conn, "attendance"))
    assert "department" not in cols


def test_employee_id_unique_and_role_checked():
    with get_db() as conn:
        _add_employee(conn)
    with pytest.raises(IntegrityError):
        with get_db() as conn:
            _add_employee(conn)  # duplicate employee_id (DR1)
    with pytest.raises(IntegrityError):
        with get_db() as conn:
            _add_employee(conn, "E002", role="manager")  # DR5


def test_attendance_rules_enforced_by_db():
    with get_db() as conn:
        _add_employee(conn)
        conn.execute("INSERT INTO attendance (employee_id, date, entrance_id, clock_in, source) "
                     "VALUES ('E001', '2026-11-13', 'Welcome Door', '2026-11-13T09:00:00', 'face')")
    bad_rows = [
        # clock_out before clock_in (DR11)
        ("E001", "2026-11-12", "Welcome Door", "2026-11-12T09:00:00", "2026-11-12T08:00:00", None, "face", None),
        # unknown entrance (DR14)
        ("E001", "2026-11-11", "Back Door", "2026-11-11T09:00:00", None, None, "face", None),
        # unknown status (DR15)
        ("E001", "2026-11-10", "Welcome Door", "2026-11-10T09:00:00", None, "Late", "face", None),
        # manual entry without a reason (DR18)
        ("E001", "2026-11-09", "Welcome Door", "2026-11-09T09:00:00", None, "Manually entered", "manual", None),
        # second record for the same employee and day
        ("E001", "2026-11-13", "Second Door", "2026-11-13T10:00:00", None, None, "face", None),
    ]
    for row in bad_rows:
        with pytest.raises(IntegrityError):
            with get_db() as conn:
                conn.execute(
                    "INSERT INTO attendance (employee_id, date, entrance_id, clock_in, clock_out, "
                    "status, source, manual_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", row)


def test_admin_seeded_with_hashed_password():
    with get_db() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = 'admin'").fetchone()
    assert row is not None and row["role"] == "admin"
    assert row["password_hash"] != settings.admin_password
    assert verify_password(settings.admin_password, row["password_hash"])
    assert not verify_password("wrong", row["password_hash"])


def test_password_hash_roundtrip():
    h = hash_password("s3cret")
    assert verify_password("s3cret", h) and not verify_password("S3cret", h)


# Encryption -----------------------------------------------------------------

def test_embedding_encrypt_roundtrip():
    v = _vec()
    token = encrypt_embedding(v)
    assert v.tobytes() not in token
    assert np.allclose(decrypt_embedding(token), v)


def test_embedding_wrong_size_rejected():
    with pytest.raises(ValueError):
        encrypt_embedding(np.zeros(128, dtype=np.float32))


def test_wrong_key_cannot_decrypt(monkeypatch):
    token = encrypt_embedding(_vec())
    monkeypatch.setattr(settings, "fernet_key", Fernet.generate_key().decode())
    with pytest.raises(ValueError):
        decrypt_embedding(token)


def test_template_stored_encrypted_and_single_per_employee():
    v1, v2 = _vec(1), _vec(2)
    with get_db() as conn:
        _add_employee(conn)
        save_template(conn, "E001", v1)
        save_template(conn, "E001", v2)  # replace (FR16), not a second row (DR7)
    with get_db() as conn:
        rows = conn.execute("SELECT embedding FROM face_templates").fetchall()
    assert len(rows) == 1
    assert v2.tobytes() not in bytes(rows[0]["embedding"])  # not plaintext at rest
    [(emp, vec)] = load_all_templates()
    assert emp == "E001" and np.allclose(vec, v2)
    with get_db() as conn:
        assert delete_template(conn, "E001")
    assert load_all_templates() == []


def test_deleted_employee_templates_not_loaded():
    with get_db() as conn:
        _add_employee(conn, deleted_at=now_iso())
        save_template(conn, "E001", _vec())
    assert load_all_templates() == []


# .env generation ------------------------------------------------------------

def test_env_generated_once_and_not_overwritten(tmp_path, monkeypatch):
    monkeypatch.delenv("FERNET_KEY", raising=False)
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    env = tmp_path / ".env"
    config.ensure_env_secrets(env)
    first = env.read_text()
    assert "FERNET_KEY=" in first and "SESSION_SECRET=" in first
    key = [l for l in first.splitlines() if l.startswith("FERNET_KEY=")][0].split("=", 1)[1]
    Fernet(key.encode())  # valid key
    config.ensure_env_secrets(env)
    assert env.read_text() == first


def test_env_keeps_existing_values(tmp_path, monkeypatch):
    monkeypatch.delenv("FERNET_KEY", raising=False)
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    env = tmp_path / ".env"
    env.write_text("FERNET_KEY=keep-me\nADMIN_PASSWORD=x")
    config.ensure_env_secrets(env)
    text = env.read_text()
    assert "FERNET_KEY=keep-me" in text and text.count("FERNET_KEY=") == 1
    assert "SESSION_SECRET=" in text and "ADMIN_PASSWORD=x\n" in text


def test_env_fills_empty_values_from_example(tmp_path, monkeypatch):
    for k in ("FERNET_KEY", "SESSION_SECRET", "OFFICE_DB_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / ".env"
    env.write_text((Path(__file__).resolve().parent.parent / ".env.example").read_text(encoding="utf-8"))
    config.ensure_env_secrets(env)
    values = dict(l.split("=", 1) for l in env.read_text().splitlines() if "=" in l and not l.startswith("#"))
    Fernet(values["FERNET_KEY"].encode())  # filled in place with a valid key
    assert len(values["SESSION_SECRET"]) >= 32 and values["OFFICE_DB_PASSWORD"]
    assert env.read_text().count("FERNET_KEY=") == 1
    assert values["ADMIN_PASSWORD"] == "facetrack-demo" and values["DATABASE_URL"] == ""


# Audit log ------------------------------------------------------------------

def test_audit_append_and_list():
    audit_service.log_action("login", actor_admin_id=1, target="admin")
    audit_service.log_action("spoof_attempt", target="Welcome Door", reason="liveness failed")
    rows = audit_service.list_audit()
    assert [r["action"] for r in rows] == ["spoof_attempt", "login"]
    assert rows[1]["actor_username"] == "admin"
    assert audit_service.verify_chain()["ok"]


def test_old_audit_table_is_migrated_for_new_actions():
    # A database made before "kiosk_lockout" existed: its CHECK lists only the old actions.
    from app.core import database
    from app.core.database import AUDIT_ACTIONS, _in_list, get_db, schema_statements
    [ddl] = [st for st in schema_statements() if "CREATE TABLE IF NOT EXISTS audit_log (" in st]
    old_ddl = ddl.replace(_in_list(AUDIT_ACTIONS), _in_list(AUDIT_ACTIONS[:-1]))
    assert old_ddl != ddl
    with get_db() as conn:
        conn.execute("DROP TABLE audit_log")
        conn.execute(old_ddl)
    audit_service.log_action("login", target="admin", reason="before the upgrade")
    audit_service.log_action("spoof_attempt", target="Welcome Door", reason="before the upgrade")
    before = [dict(r) for r in audit_service.list_audit()]
    with pytest.raises(Exception):
        audit_service.log_action("kiosk_lockout", target="Welcome Door")   # old CHECK refuses it

    database._initialised.clear()
    database.init_db()   # app start: migrates the table
    audit_service.log_action("kiosk_lockout", target="Welcome Door", reason="after the upgrade")
    after = [dict(r) for r in audit_service.list_audit()]
    assert after[1:] == before   # old rows unchanged (newest first)
    assert after[0]["action"] == "kiosk_lockout"
    assert audit_service.verify_chain() == {"ok": True, "checked": 3, "first_bad_id": None}
    database._initialised.clear()
    database.init_db()   # running it again changes nothing
    assert audit_service.verify_chain()["checked"] == 3


def test_audit_rejects_unknown_action():
    with pytest.raises(ValueError):
        audit_service.log_action("edit_audit")


def test_audit_has_no_update_or_delete_api():
    public = {n for n in dir(audit_service) if not n.startswith("_")}
    assert not any(w in n for n in public for w in ("update", "delete", "remove", "edit"))


def test_audit_tampering_detected():
    for i in range(3):
        audit_service.log_action("manual_entry", actor_admin_id=1, target=f"E00{i}", reason="test")
    with get_db() as conn:
        conn.execute("UPDATE audit_log SET reason = 'changed' WHERE id = 2")
    result = audit_service.verify_chain()
    assert not result["ok"] and result["first_bad_id"] == 2


def test_audit_deletion_detected():
    for i in range(3):
        audit_service.log_action("login", actor_admin_id=1)
    with get_db() as conn:
        conn.execute("DELETE FROM audit_log WHERE id = 2")
    assert not audit_service.verify_chain()["ok"]


def test_audit_rolls_back_with_callers_transaction():
    with pytest.raises(RuntimeError):
        with get_db() as conn:
            audit_service.log_action("register_employee", actor_admin_id=1, target="E9", conn=conn)
            raise RuntimeError("registration failed")
    assert audit_service.list_audit() == []
