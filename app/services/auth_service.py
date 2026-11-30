# app/services/auth_service.py
# FaceTrack login (FR10), stage 2: JWT.
#   - Passwords are checked against bcrypt hashes; the password is never logged or stored.
#   - A wrong username and a wrong password give the same error, and take about the
#     same time (a dummy hash is checked when the username does not exist).
#   - A successful login returns a signed JWT (HS256, key SESSION_SECRET) with the claims
#     sub (username), uid (user id), role, iat, exp (8 hours) and jti (a random token ID).
#     It travels in an HttpOnly, Secure, SameSite=Lax cookie. The token is not stored.
#   - Every request checks the signature (HS256 only), the expiry against the app clock,
#     that the jti has not been revoked, and that the user still exists with the same role.
#   - Logout revokes the token: its jti is kept in revoked_tokens until the token would
#     have expired, then forgotten.
import secrets
from datetime import datetime, timedelta

import jwt

from app.core import timeutil
from app.core.config import settings
from app.core.database import ROLES, get_db
from app.core.security import hash_password, verify_password
from app.services import audit_service

SESSION_COOKIE = "facetrack_token"
SESSION_HOURS = 8
ALGORITHM = "HS256"
REQUIRED_CLAIMS = ["sub", "uid", "role", "iat", "exp", "jti"]
MIN_SECRET_LENGTH = 32
LOGIN_ERROR = "Incorrect username or password."
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


class AuthError(Exception):
    def __init__(self, message: str, status: int = 401):
        super().__init__(message)
        self.message, self.status = message, status


def _secret() -> str:
    """The HS256 signing key. Refuse to run with a short or missing key."""
    key = settings.session_secret or ""
    if len(key) < MIN_SECRET_LENGTH:
        raise RuntimeError(f"SESSION_SECRET must be at least {MIN_SECRET_LENGTH} characters. Check the .env file.")
    return key


def _now_ts() -> int:
    return int(timeutil.now().timestamp())


def create_token(user_id: int, username: str, role: str) -> tuple[str, dict]:
    """Sign a login token. Returns (token, claims)."""
    now = _now_ts()
    claims = {"sub": username, "uid": user_id, "role": role, "iat": now,
              "exp": now + SESSION_HOURS * 3600, "jti": secrets.token_urlsafe(16)}
    return jwt.encode(claims, _secret(), algorithm=ALGORITHM), claims


def decode_token(token: str | None) -> dict | None:
    """Verified claims, or None for any invalid, tampered, expired or malformed token.
    Expiry is checked against the app clock (timeutil), so it follows the office time zone
    and can be tested with a frozen clock."""
    if not token:
        return None
    try:
        claims = jwt.decode(token, _secret(), algorithms=[ALGORITHM],
                            options={"require": REQUIRED_CLAIMS, "verify_exp": False, "verify_iat": False})
    except jwt.PyJWTError:
        return None
    if not isinstance(claims.get("exp"), int) or claims["exp"] <= _now_ts():
        return None
    if claims.get("role") not in ROLES or not isinstance(claims.get("uid"), int):
        return None
    return claims


def _iso(ts: int) -> str:
    return timeutil.iso(datetime.fromtimestamp(ts, tz=timeutil.TZ))


def _forget_expired_revocations(conn) -> None:
    conn.execute("DELETE FROM revoked_tokens WHERE expires_at <= ?", (timeutil.iso(timeutil.now()),))


def create_user(username: str, password: str, role: str = "employee") -> int:
    """Create a portal account (used by tests and setup scripts)."""
    if role not in ROLES:
        raise ValueError("Role must be employee or admin")
    with get_db() as conn:
        return conn.execute(
            "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?) RETURNING id",
            (username.strip(), hash_password(password), role, timeutil.iso(timeutil.now())),
        ).fetchone()[0]


def login(username: str, password: str) -> tuple[str, dict]:
    """Check credentials, issue a JWT and audit the attempt.
    Returns (token, {"username", "role"}). Raises AuthError on failure."""
    name = (username or "").strip()
    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE username = ?", (name,)).fetchone()
        ok = verify_password(password or "", user["password_hash"] if user else _DUMMY_HASH)
        ok = ok and user is not None
        # Audit target: the username only when it exists, so a password typed into
        # the username box by mistake is never written to the log.
        target = name if user else "(unknown username)"
        if not ok:
            audit_service.log_action("login", target=target, reason="Failed: incorrect username or password",
                                     conn=conn)
        else:
            _forget_expired_revocations(conn)
            token, _ = create_token(user["id"], user["username"], user["role"])
            audit_service.log_action("login", actor_admin_id=user["id"] if user["role"] == "admin" else None,
                                     target=name, reason=f"Success ({user['role']})", conn=conn)
    if not ok:
        raise AuthError(LOGIN_ERROR)
    return token, {"username": user["username"], "role": user["role"]}


def session_user(token: str | None) -> dict | None:
    """Return {"id", "username", "role"} for a valid token, else None."""
    claims = decode_token(token)
    if claims is None:
        return None
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM revoked_tokens WHERE jti = ?", (claims["jti"],)).fetchone():
            return None
        user = conn.execute("SELECT id, username, role FROM users WHERE id = ?", (claims["uid"],)).fetchone()
    # the account must still exist, with the same name and role as when the token was issued
    if user is None or user["username"] != claims["sub"] or user["role"] != claims["role"]:
        return None
    return {"id": user["id"], "username": user["username"], "role": user["role"]}


def logout(token: str | None) -> None:
    """Revoke the token until it would have expired. Invalid tokens are ignored."""
    claims = decode_token(token)
    if claims is None:
        return
    with get_db() as conn:
        _forget_expired_revocations(conn)
        conn.execute("INSERT INTO revoked_tokens (jti, expires_at) VALUES (?, ?) ON CONFLICT (jti) DO NOTHING",
                     (claims["jti"], _iso(claims["exp"])))
