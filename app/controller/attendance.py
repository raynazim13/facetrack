# app/controller/attendance.py
# FaceTrack admin API: attendance history, Excel export, manual entry, audit log.
# Replaces the senior's /api/recognize attendance routes.
from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from app.core import timeutil
from app.core.auth import require_admin
from app.services import attendance_service, audit_service
from app.services.attendance_service import AttendanceError

router = APIRouter(tags=["Attendance"])


def _error(e: AttendanceError) -> JSONResponse:
    return JSONResponse(status_code=e.status, content={"detail": e.message, "fields": e.fields, "code": e.code})


def _filters(employee_id: str | None = None, department: str | None = None,
             date_from: str | None = None, date_to: str | None = None,
             status: str | None = None, entrance: str | None = None) -> dict:
    return dict(employee_id=employee_id, department=department, date_from=date_from,
                date_to=date_to, status=status, entrance=entrance)


@router.get("/attendance")
def get_attendance(filters: dict = Depends(_filters), limit: int = Query(500, ge=1, le=5000),
                   offset: int = Query(0, ge=0), admin: dict = Depends(require_admin)):
    try:
        data = attendance_service.list_attendance(limit=limit, offset=offset, **filters)
    except AttendanceError as e:
        return _error(e)
    return {**data, "statuses": attendance_service.FILTER_STATUSES}


@router.get("/attendance/export.xlsx")
def export_attendance(filters: dict = Depends(_filters), admin: dict = Depends(require_admin)):
    try:
        content = attendance_service.export_xlsx(**filters)
    except AttendanceError as e:
        return _error(e)
    name = f"facetrack-attendance-{timeutil.today().isoformat()}.xlsx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


class ManualEntryIn(BaseModel):
    employee_id: str
    date: str                 # YYYY-MM-DD
    clock_in: str             # HH:MM, office-local
    clock_out: str | None = None
    entrance: str
    reason: str


@router.post("/attendance/manual")
def manual_entry(body: ManualEntryIn, admin: dict = Depends(require_admin)):
    try:
        return attendance_service.manual_entry(
            body.employee_id, body.date, body.clock_in, body.clock_out,
            body.entrance, body.reason, admin["id"])
    except AttendanceError as e:
        return _error(e)


@router.get("/audit")
def get_audit(limit: int = Query(200, ge=1, le=1000), offset: int = Query(0, ge=0),
              action: str | None = None, admin: dict = Depends(require_admin)):
    """Read only. There are no endpoints to change or delete audit entries."""
    return {"entries": audit_service.list_audit(limit, offset, action),
            "chain": audit_service.verify_chain()}
