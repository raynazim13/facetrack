# main.py
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi import Request

# FaceTrack: the senior's enroll (saved photos to disk), camera (OpenCV window) and
# recognize (old one-row-per-day attendance) routers are no longer registered.
# Their files are kept, unused.
from app.controller import settings, employees, attendance, auth, kiosk, pages, dashboard, internal
from app.core.auth import require_admin
from fastapi import Depends
from fastapi.staticfiles import StaticFiles
from app.core.logger import setup_logger, get_logger
from app.core.config import settings as app_settings
from app.core.database import init_db           # FaceTrack schema (employees, attendance, audit...)
from app.services.enrollment import purge_legacy_face_data
from app.services.attendance_service import mark_missing_out
from app.services import sync_cloud, sync_office

setup_logger()
logger = get_logger(__name__)

@asynccontextmanager # startup and shutdown logic using lifespan function 
async def lifespan(app: FastAPI):
    role = app_settings.facetrack_role
    logger.info(f"Starting up Face Recognition Application · zone {role}")

    init_db()  # FaceTrack: create tables (only this zone's tables) and seed the admin account
    if role != "cloud":
        purge_legacy_face_data()  # FaceTrack: remove photos/unencrypted embeddings left by the senior version
    if role != "office":
        mark_missing_out()        # FaceTrack: past days with no clock-out become "Missing out" (also run on every query)
    if role == "cloud":
        sync_cloud.snapshot_employees()   # hybrid: give a fresh office its employee list
    if role == "office" and app_settings.sync_worker_enabled:
        sync_office.start()               # hybrid: outbox push and command pull, in the background
    # FaceTrack: the senior's cleanupScheduler is no longer started. It only deleted
    # auto-captured photos, and auto-capture is disabled (frames are never stored, NFR3/NFR4).
    yield
    if role == "office":
        sync_office.stop()


def create_app(role: str | None = None) -> FastAPI:
    """Build the app for one zone (docs/HYBRID_DESIGN.md): "all" (single process, default),
    "office" (kiosk, face engine, photo upload) or "cloud" (admin portal, history, audit)."""
    role = role or app_settings.facetrack_role
    app = FastAPI(
        title="Face Recognition System",
        description="Admin API for enrollment, recognition, and settings management",
        lifespan=lifespan
    )

    if role == "office" and app_settings.cloud_public_url:
        # Hybrid: the admin page (cloud origin) uploads face photos straight to office-api
        # with the admin's login cookie, so this origin is allowed with credentials.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[app_settings.cloud_public_url.rstrip("/")],
            allow_credentials=True,
            allow_methods=["POST", "PUT"],
            allow_headers=["*"],
        )
    else:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=app_settings.allowed_origins,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    # ─ Routers -
    # FaceTrack: login is open; every admin router requires an admin session (FR10).
    # Kiosk routes are open: employees use the kiosk without logging in.
    ADMIN_ONLY = [Depends(require_admin)]
    if role in ("all", "cloud"):
        app.include_router(auth.router, prefix="/api")
        app.include_router(employees.router, prefix="/api", dependencies=ADMIN_ONLY)
        app.include_router(attendance.router, prefix="/api", dependencies=ADMIN_ONLY)
        app.include_router(dashboard.router, prefix="/api", dependencies=ADMIN_ONLY)
    if role in ("all", "office"):
        app.include_router(kiosk.router, prefix="/api")
        app.include_router(employees.face_router, prefix="/api", dependencies=ADMIN_ONLY)
    if role == "cloud":
        app.include_router(internal.router)   # office-api only: service token, allow-listed bodies
    app.include_router(settings.router, prefix="/api", dependencies=ADMIN_ONLY)  # senior's threshold API, now protected

    # FaceTrack web UI: plain HTML/CSS/JS served by FastAPI (NFR9)
    app.include_router(pages.router)
    app.mount("/static", StaticFiles(directory=pages.STATIC_DIR), name="static")

    @app.get("/")
    async def root():
        return {
            "status": "ok",
            "message": "Face Recognition API is running",
            "zone": role,
            "docs": "/docs",
            "openapi": "/openapi.json",
        }

    @app.exception_handler(Exception)
    async def exception_handler(request: Request, exc: Exception):

        logger.exception(f"Unhandled exception: {exc}")

        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "message": "Internal Server Error"
            }
        )

    return app


app = create_app()
