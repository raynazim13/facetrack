# app/controller/pages.py
# FaceTrack web pages (plain HTML, CSS and JavaScript, no build step).
#
# Hybrid split: the kiosk is served by office-api and the admin portal by cloud-api. Each
# zone redirects the other zone's page, so an old bookmark still works. /admin/zone.js tells
# the admin page where office-api is, for the photo upload (empty in the single-process app).
import json
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, RedirectResponse, Response

from app.core import zone
from app.core.config import settings

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
router = APIRouter(include_in_schema=False)

# No caching, so an updated kiosk page is picked up straight away.
NO_STORE = {"Cache-Control": "no-store"}


def _elsewhere(base: str, path: str, request: Request) -> RedirectResponse:
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(base.rstrip("/") + path + query, status_code=307)


@router.get("/kiosk")
def kiosk_page(request: Request):
    """Kiosk screens. Open with ?entrance=welcome or ?entrance=second.
    Add &preview=<screen> to view a screen with sample data (no requests are made)."""
    if zone.is_cloud() and settings.office_public_url:
        return _elsewhere(settings.office_public_url, "/kiosk", request)
    return FileResponse(STATIC_DIR / "kiosk" / "index.html", headers=NO_STORE)


@router.get("/admin")
def admin_page(request: Request):
    """Admin portal. The page itself is public; every data request needs an admin session,
    and the page shows the login form when there is none."""
    if zone.is_office() and settings.cloud_public_url:
        return _elsewhere(settings.cloud_public_url, "/admin", request)
    return FileResponse(STATIC_DIR / "admin" / "index.html", headers=NO_STORE)


@router.get("/admin/zone.js")
def admin_zone():
    """Where the admin page sends face photos: office-api in the hybrid split, else this server."""
    office = settings.office_public_url.rstrip("/") if zone.is_cloud() else ""
    return Response(f"window.FACETRACK_OFFICE_URL = {json.dumps(office)};\n",
                    media_type="text/javascript", headers=NO_STORE)
