# app/core/auth.py
# FaceTrack route protection (FR10). Admin routes depend on require_admin.
# Kiosk routes use no login.
#
# Hybrid split: users and revoked tokens live in the cloud. In the office zone (photo upload
# and threshold settings) the admin JWT cookie is first checked locally (signature, expiry,
# role) and then confirmed with the cloud (not logged out, account unchanged). If the cloud
# cannot be reached the request is refused (fail closed); the kiosk never needs this.
from fastapi import HTTPException, Request

from app.core import zone
from app.services import auth_service


def _office_user(token: str | None) -> dict | None:
    from app.services import cloud_client
    claims = auth_service.decode_token(token)
    if claims is None:
        return None
    try:
        body = cloud_client.call("POST", "/internal/auth/check", json={"token": token})
    except cloud_client.CloudRefused:
        return None
    except cloud_client.CloudUnavailable:
        raise HTTPException(status_code=503, detail="The admin portal cannot be reached right now, so your "
                                                    "login cannot be confirmed. Please try again shortly.")
    return body.get("user")


def current_user(request: Request) -> dict:
    """401 when there is no valid session cookie."""
    token = request.cookies.get(auth_service.SESSION_COOKIE)
    user = _office_user(token) if zone.is_office() else auth_service.session_user(token)
    if user is None:
        raise HTTPException(status_code=401, detail="Please log in to continue.")
    return user


def require_admin(request: Request) -> dict:
    """401 without a session, 403 when logged in without the admin role."""
    user = current_user(request)
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="This area is for administrators only.")
    return user
