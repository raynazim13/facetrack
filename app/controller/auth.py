# app/controller/auth.py
# FaceTrack login API. Session cookie: HttpOnly, Secure, SameSite=Lax, 8 hours.
# Secure: the browser only sends it over HTTPS (the app is served over TLS, see RUN_GUIDE.md).
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.core.auth import current_user
from app.services import auth_service

router = APIRouter(prefix="/auth", tags=["Auth"])


class LoginIn(BaseModel):
    username: str
    password: str


@router.post("/login")
def login(body: LoginIn, response: Response):
    try:
        token, user = auth_service.login(body.username, body.password)
    except auth_service.AuthError as e:
        return JSONResponse(status_code=e.status, content={"detail": e.message})
    response.set_cookie(
        key=auth_service.SESSION_COOKIE, value=token,
        max_age=auth_service.SESSION_HOURS * 3600, path="/",
        httponly=True, samesite="lax", secure=True,
    )
    return user


@router.post("/logout")
def logout(request: Request, response: Response):
    auth_service.logout(request.cookies.get(auth_service.SESSION_COOKIE))
    response.delete_cookie(auth_service.SESSION_COOKIE, path="/", httponly=True, samesite="lax", secure=True)
    return {"message": "Logged out"}


@router.get("/me")
def me(user: dict = Depends(current_user)):
    return {"username": user["username"], "role": user["role"]}
