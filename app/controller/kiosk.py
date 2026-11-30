# app/controller/kiosk.py
# FaceTrack kiosk API. No login (FR10): employees check in at the kiosk without one.
# Replaces the senior's OpenCV camera window (app/controller/camera.py).
from fastapi import APIRouter, File, Form, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.services import kiosk_service
from app.services.attendance_service import AttendanceError
from app.services.kiosk_service import KioskError

router = APIRouter(prefix="/kiosk", tags=["Kiosk"])


@router.get("/config")
def config():
    """Liveness window for the kiosk page: frames per scan and the gap between them."""
    return kiosk_service.window_settings()


@router.post("/scan")
async def scan(image: list[UploadFile] = File(...), entrance: str = Form(...)):
    """The camera frames of one scan (JPEG or PNG, ideally 640x480), sent as repeated
    "image" fields; how many is set by liveness_window_frames (GET /api/kiosk/config).
    The frames are only held in memory for this request."""
    data = []
    for part in image[:kiosk_service.MAX_FRAMES + 1]:
        data.append(await part.read())
    for part in image:
        await part.close()
    try:
        return kiosk_service.scan(data, entrance)
    except (KioskError, AttendanceError) as e:
        return JSONResponse(status_code=e.status, content={"detail": e.message})
    finally:
        data.clear()


class CheckoutIn(BaseModel):
    employee_id: str
    scan_token: str


@router.post("/checkout")
def checkout(body: CheckoutIn):
    """Needs the single-use token from an "already_checked_in" scan in the last 60 s."""
    try:
        return kiosk_service.checkout(body.employee_id, body.scan_token)
    except AttendanceError as e:
        return JSONResponse(status_code=e.status, content={"detail": e.message, "code": e.code})
