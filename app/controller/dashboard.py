# app/controller/dashboard.py
# FaceTrack admin dashboard API (admin only, set in main.py). Aggregates only.
from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

from app.core import timeutil
from app.services import dashboard_service
from app.services.attendance_service import AttendanceError

router = APIRouter(prefix="/dashboard", tags=["Dashboard"])


def _error(e: AttendanceError) -> JSONResponse:
    return JSONResponse(status_code=e.status, content={"detail": e.message, "fields": e.fields})


@router.get("/summary")
def summary(department: str | None = None, date_from: str | None = None, date_to: str | None = None):
    """All dashboard widgets for one department (or all) and date range (default last 30 days)."""
    try:
        return dashboard_service.summary(department, date_from, date_to)
    except AttendanceError as e:
        return _error(e)


@router.get("/export-powerbi.xlsx")
def export_power_bi(department: str | None = None, date_from: str | None = None, date_to: str | None = None):
    """Flat .xlsx of the filtered records, one Excel table, for connecting to Power BI."""
    try:
        content = dashboard_service.export_power_bi(department, date_from, date_to)
    except AttendanceError as e:
        return _error(e)
    name = f"facetrack-powerbi-{timeutil.today().isoformat()}.xlsx"
    return Response(content=content,
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})
