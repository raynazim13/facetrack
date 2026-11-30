# tests/test_auth.py
# Task 5 and stack stages 1 and 2: login, JWT cookie, roles and protection of every admin route.
import base64
import json
import re
import sqlite3
from datetime import datetime, timedelta

import jwt
import pytest
from fastapi.testclient import TestClient

from conftest import db_contains, login_as

from app.core import database, timeutil
from app.core.config import settings
from app.core.database import get_db
from app.services import audit_service, auth_service

OPEN_PREFIXES = ("/api/auth", "/api/kiosk")  # FR10: kiosk and login need no admin session


@pytest.fixture
def client():
    import main
    with TestClient(main.app, base_url="https://testserver") as c:
        yield c


@pytest.fixture
def employee_user():
    auth_service.create_user("nik", "employee-pass-1", role="employee")
    return ("nik", "employee-pass-1")


def admin_routes():
    """Every (method, path) under /api except kiosk and auth, with path params filled in."""
    import main
    out = []
    for route in main.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/") or path.startswith(OPEN_PREFIXES):
            continue
        filled = re.sub(r"\{[^}]+\}", "E1", path)
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            out.append((method, filled))
    return out


# Login ----------------------------------------------------------------------

def test_login_sets_secure_session_cookie(client):
    r = login_as(client)
    assert r.json() == {"username": "admin", "role": "admin"}
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"{auth_service.SESSION_COOKIE}=")
    assert "HttpOnly" in cookie
    assert "samesite=lax" in cookie.lower()
    assert "Max-Age=28800" in cookie  # 8 hours
    assert "Path=/" in cookie
    assert "; Secure" in cookie  # only sent over HTTPS (stage 1, TLS)


def test_secure_cookie_not_sent_over_plain_http(client):
    """A cookie marked Secure is kept by the client but never sent on an http:// request."""
    login_as(client)
    assert client.get("/api/auth/me").status_code == 200                       # https: sent
    assert client.get("http://testserver/api/auth/me").status_code == 401       # http: not sent


def test_logout_cookie_deletion_is_secure(client):
    login_as(client)
    r = client.post("/api/auth/logout")
    assert "; Secure" in r.headers["set-cookie"] and "Max-Age=0" in r.headers["set-cookie"]


def test_cookie_holds_signed_jwt_not_stored_server_side(client, temp_db):
    """Stage 2: the cookie is an HS256 JWT with username, role, exp (8 h) and jti; nothing is stored."""
    login_as(client)
    token = client.cookies.get(auth_service.SESSION_COOKIE)
    assert jwt.get_unverified_header(token)["alg"] == "HS256"
    claims = jwt.decode(token, settings.session_secret, algorithms=["HS256"], options={"verify_exp": False})
    assert claims["sub"] == "admin" and claims["role"] == "admin" and claims["jti"]
    assert claims["exp"] - claims["iat"] == 8 * 3600
    assert not db_contains(token.encode(), temp_db)
    with get_db() as conn:
        tables = database.table_names(conn)
    assert "sessions" not in tables and "revoked_tokens" in tables


def test_me_returns_username_and_role_only(client):
    login_as(client)
    r = client.get("/api/auth/me")
    assert r.status_code == 200 and r.json() == {"username": "admin", "role": "admin"}


def test_me_without_session(client):
    assert client.get("/api/auth/me").status_code == 401


def test_same_error_for_wrong_username_and_wrong_password(client):
    bad_user = client.post("/api/auth/login", json={"username": "nobody", "password": settings.admin_password})
    bad_pass = client.post("/api/auth/login", json={"username": "admin", "password": "wrong-password"})
    assert bad_user.status_code == bad_pass.status_code == 401
    assert bad_user.json() == bad_pass.json() == {"detail": "Incorrect username or password."}
    assert "set-cookie" not in bad_user.headers and "set-cookie" not in bad_pass.headers


def test_login_attempts_audited_without_password(client, temp_db):
    secret_typed = "Sup3r-Secret-Typed"
    client.post("/api/auth/login", json={"username": "admin", "password": secret_typed})
    client.post("/api/auth/login", json={"username": secret_typed, "password": "x"})  # password in the username box
    login_as(client)
    entries = audit_service.list_audit(action="login")
    assert [e["reason"] for e in entries] == [
        "Success (admin)",
        "Failed: incorrect username or password",
        "Failed: incorrect username or password",
    ]
    assert entries[0]["actor_username"] == "admin"
    assert entries[1]["target"] == "(unknown username)" and entries[2]["target"] == "admin"
    # the typed secret appears nowhere in the audit log or the database file
    for e in entries:
        assert secret_typed not in str(e)
    assert not db_contains(secret_typed.encode(), temp_db)
    assert not db_contains(settings.admin_password.encode(), temp_db)
    assert audit_service.verify_chain()["ok"]


# Roles ----------------------------------------------------------------------

def test_no_cookie_gets_401(client):
    r = client.get("/api/employees")
    assert r.status_code == 401 and r.json()["detail"] == "Please log in to continue."


def test_employee_role_gets_403(client, employee_user):
    login_as(client, *employee_user)
    assert client.get("/api/auth/me").json() == {"username": "nik", "role": "employee"}
    r = client.get("/api/employees")
    assert r.status_code == 403 and "administrators" in r.json()["detail"]


def test_admin_gets_200(client):
    login_as(client)
    for path in ("/api/employees", "/api/attendance", "/api/audit", "/api/settings/",
                 "/api/attendance/export.xlsx"):
        assert client.get(path).status_code == 200, path


# Logout and expiry -----------------------------------------------------------

def test_logout_invalidates_session(client):
    login_as(client)
    token = client.cookies.get(auth_service.SESSION_COOKIE)
    r = client.post("/api/auth/logout")
    assert r.status_code == 200
    assert auth_service.SESSION_COOKIE in r.headers["set-cookie"]  # cookie cleared in the browser
    assert client.get("/api/employees").status_code == 401
    # replaying the old cookie value does not work either: its jti is revoked server-side
    client.cookies.set(auth_service.SESSION_COOKIE, token)
    assert client.get("/api/employees").status_code == 401
    jti = auth_service.decode_token(token)["jti"]
    with get_db() as conn:
        assert conn.execute("SELECT jti FROM revoked_tokens").fetchall()[0][0] == jti


def test_logout_without_session_is_harmless(client):
    assert client.post("/api/auth/logout").status_code == 200


def test_expired_session_refused(client, monkeypatch):
    t = {"now": datetime(2026, 11, 13, 9, 0, tzinfo=timeutil.TZ)}
    monkeypatch.setattr(timeutil, "now", lambda: t["now"])
    login_as(client)
    t["now"] += timedelta(hours=7, minutes=59)
    assert client.get("/api/employees").status_code == 200
    t["now"] += timedelta(minutes=1)  # exactly 8 hours after login
    assert client.get("/api/employees").status_code == 401
    assert client.get("/api/auth/me").status_code == 401


def test_revoked_tokens_forgotten_after_they_expire(client, monkeypatch):
    """Revoked jtis are only remembered until the token would have expired anyway."""
    t = {"now": datetime(2026, 11, 13, 9, 0, tzinfo=timeutil.TZ)}
    monkeypatch.setattr(timeutil, "now", lambda: t["now"])
    login_as(client)
    client.post("/api/auth/logout")
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM revoked_tokens").fetchone()[0] == 1
    t["now"] += timedelta(hours=9)
    login_as(client)
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM revoked_tokens").fetchone()[0] == 0


# JWT checks (stage 2) --------------------------------------------------------

def _forge(claims=None, secret=None, algorithm="HS256", **overrides):
    """Build a token by hand, as an attacker or a broken client would."""
    now = int(timeutil.now().timestamp())
    body = {"sub": "admin", "uid": 1, "role": "admin", "iat": now, "exp": now + 3600, "jti": "forged-jti"}
    body.update(claims or {})
    body.update(overrides)
    return jwt.encode(body, secret or settings.session_secret, algorithm=algorithm)


def _with_token(client, token):
    client.cookies.set(auth_service.SESSION_COOKIE, token)
    return client.get("/api/employees").status_code


def test_correctly_signed_token_accepted(client):
    assert _with_token(client, _forge()) == 200


def test_tampered_token_refused(client, employee_user):
    """An employee edits the payload of their own token to say role=admin: signature fails."""
    login_as(client, *employee_user)
    token = client.cookies.get(auth_service.SESSION_COOKIE)
    header, payload, signature = token.split(".")
    claims = jwt.decode(token, settings.session_secret, algorithms=["HS256"], options={"verify_exp": False})
    claims["role"] = "admin"
    forged_payload = base64.urlsafe_b64encode(json.dumps(claims, separators=(",", ":")).encode()).rstrip(b"=").decode()
    client.cookies.clear()
    assert _with_token(client, f"{header}.{forged_payload}.{signature}") == 401


def test_token_signed_with_another_key_refused(client):
    assert _with_token(client, _forge(secret="some-other-secret-that-is-long-enough-0123")) == 401


def test_unsigned_alg_none_token_refused(client):
    now = int(timeutil.now().timestamp())
    body = {"sub": "admin", "uid": 1, "role": "admin", "iat": now, "exp": now + 3600, "jti": "x"}
    unsigned = jwt.encode(body, key=None, algorithm="none")
    assert _with_token(client, unsigned) == 401


def test_expired_token_refused(client):
    now = int(timeutil.now().timestamp())
    assert _with_token(client, _forge(iat=now - 9 * 3600, exp=now - 3600)) == 401
    assert _with_token(client, _forge(exp=now)) == 401                 # expiring this second


@pytest.mark.parametrize("missing", ["sub", "uid", "role", "exp", "jti", "iat"])
def test_token_missing_a_claim_refused(client, missing):
    now = int(timeutil.now().timestamp())
    body = {"sub": "admin", "uid": 1, "role": "admin", "iat": now, "exp": now + 3600, "jti": "x"}
    del body[missing]
    assert _with_token(client, jwt.encode(body, settings.session_secret, algorithm="HS256")) == 401


def test_wrong_role_token_gets_403(client, employee_user):
    uid = [r for r in database_rows("SELECT id FROM users WHERE username = 'nik'")][0]
    token = _forge(sub="nik", uid=uid, role="employee")
    assert _with_token(client, token) == 403
    client.cookies.set(auth_service.SESSION_COOKIE, token)
    assert client.get("/api/auth/me").json() == {"username": "nik", "role": "employee"}


def test_token_role_must_match_the_account(client, employee_user):
    """A validly signed token claiming admin for an employee account is refused (401)."""
    uid = [r for r in database_rows("SELECT id FROM users WHERE username = 'nik'")][0]
    assert _with_token(client, _forge(sub="nik", uid=uid, role="admin")) == 401


def test_token_for_deleted_or_unknown_user_refused(client):
    assert _with_token(client, _forge(sub="ghost", uid=999)) == 401
    assert _with_token(client, _forge(role="superuser")) == 401


def test_revoked_token_refused(client):
    token = _forge(jti="revoke-me")
    assert _with_token(client, token) == 200
    auth_service.logout(token)
    assert _with_token(client, token) == 401
    assert _with_token(client, _forge(jti="still-fine")) == 200      # other tokens unaffected


def test_garbage_cookie_refused(client):
    for bad in ("not-a-jwt", "a.b.c", "", "e30.e30."):
        assert _with_token(client, bad) == 401


def test_short_signing_key_rejected(monkeypatch):
    monkeypatch.setattr(settings, "session_secret", "too-short")
    with pytest.raises(RuntimeError):
        auth_service.create_token(1, "admin", "admin")


def database_rows(sql):
    with get_db() as conn:
        return [r[0] for r in conn.execute(sql).fetchall()]


# Every admin route is protected ---------------------------------------------

def test_route_list_covers_admin_api():
    routes = admin_routes()
    paths = {p for _, p in routes}
    assert {"/api/employees", "/api/attendance", "/api/attendance/manual",
            "/api/attendance/export.xlsx", "/api/audit", "/api/employees/E1/face",
            "/api/settings/"} <= paths
    assert len(routes) >= 12


def test_every_admin_route_needs_login(client):
    for method, path in admin_routes():
        r = client.request(method, path)
        assert r.status_code == 401, (method, path, r.status_code)


def test_every_admin_route_refuses_employee_role(client, employee_user):
    login_as(client, *employee_user)
    for method, path in admin_routes():
        r = client.request(method, path)
        assert r.status_code == 403, (method, path, r.status_code)


def test_every_admin_route_refuses_expired_session(client, monkeypatch):
    t = {"now": datetime(2026, 11, 13, 9, 0, tzinfo=timeutil.TZ)}
    monkeypatch.setattr(timeutil, "now", lambda: t["now"])
    login_as(client)
    t["now"] += timedelta(hours=8)
    for method, path in admin_routes():
        assert client.request(method, path).status_code == 401, (method, path)


def test_admin_passes_auth_on_every_route(client):
    """With an admin session no route answers 401 or 403 (it may still reject the
    empty request body with 422 or a missing employee with 404)."""
    login_as(client)
    for method, path in admin_routes():
        r = client.request(method, path)
        assert r.status_code not in (401, 403), (method, path, r.status_code)


def test_placeholder_auth_removed():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "app/core/auth.py").read_text(encoding="utf-8")
    assert "TEMPORARY" not in src and "WHERE username = 'admin'" not in src


# Old databases ---------------------------------------------------------------

def test_users_table_migrated_from_admin_only_check(tmp_path, monkeypatch):
    """The SQLite fallback upgrades databases made before task 5. This code path only
    exists for SQLite, so this test always runs on its own SQLite file, even when the rest
    of the suite runs against PostgreSQL."""
    monkeypatch.setattr(settings, "database_url", "")
    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, "
                 "password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'admin' "
                 "CHECK (role IN ('admin')), created_at TEXT NOT NULL)")
    conn.execute("INSERT INTO users VALUES (1, 'admin', 'hash', 'admin', '2026-11-13T00:00:00')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(settings, "db_path", old)
    database._initialised.clear()
    database.init_db()
    auth_service.create_user("staff", "pw-123456", role="employee")
    with get_db() as c:
        rows = [tuple(r) for r in c.execute("SELECT id, username, role FROM users ORDER BY id")]
    assert rows == [(1, "admin", "admin"), (2, "staff", "employee")]
