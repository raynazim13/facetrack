# app/controller/employees.py
# FaceTrack admin API for employees and face data (FR9, FR16, FR17).
# Replaces the senior's /api/enroll routes, which saved photos to disk.
from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.core.auth import require_admin
from app.core.config import DEPARTMENTS
from app.core import zone
from app.services import employee_service, sync_office
from app.services.enrollment import EnrollmentError, delete_face, record_consent_and_identity, register_face

router = APIRouter(prefix="/employees", tags=["Employees"])
# Hybrid split: photo upload and replace run in the office zone only (photos never reach the
# cloud). In the single-process app both routers are mounted.
face_router = APIRouter(prefix="/employees", tags=["Employees (face data, office zone)"])


def _error(e: EnrollmentError) -> JSONResponse:
    return JSONResponse(status_code=e.status,
                        content={"detail": e.message, "fields": e.fields, "photos": e.photos})


class EmployeeIn(BaseModel):
    employee_id: str
    full_name: str
    department: str
    work_email: str | None = None
    role: str = "employee"


@router.get("")
def list_employees(department: str | None = None, admin: dict = Depends(require_admin)):
    employees = employee_service.list_employees(department)
    return {"total": len(employees), "employees": employees, "departments": DEPARTMENTS}


@router.post("", status_code=201)
def create_employee(body: EmployeeIn, admin: dict = Depends(require_admin)):
    try:
        return employee_service.create_employee(
            body.employee_id, body.full_name, body.department, body.work_email, body.role, admin["id"])
    except EnrollmentError as e:
        return _error(e)


@router.get("/{employee_id}")
def get_employee(employee_id: str, admin: dict = Depends(require_admin)):
    try:
        return employee_service.get_employee(employee_id)
    except EnrollmentError as e:
        return _error(e)


async def _read_photos(front, left, right) -> dict[str, tuple[str, bytes]]:
    """Read uploads into memory and close them at once, so any temporary
    spool file the server created is removed straight away."""
    photos = {}
    for slot, upload in (("front", front), ("left", left), ("right", right)):
        if upload is None or not upload.filename:
            continue
        data = await upload.read()
        await upload.close()
        photos[slot] = (upload.filename, data)
    return photos


async def _face(employee_id, front, left, right, consent_confirmed, identity_checked, admin, replace):
    emp_id = employee_id.strip().upper()
    photos = await _read_photos(front, left, right)
    try:
        # DR8/DR9: consent and identity check are recorded before any photo is processed
        if zone.is_office():
            _confirm_consent_with_cloud(emp_id, admin["id"], consent_confirmed, identity_checked)
        else:
            record_consent_and_identity(emp_id, admin["id"], consent_confirmed, identity_checked)
        result = register_face(emp_id, photos, admin["id"], replace=replace)
        if zone.is_office():
            sync_office.flush()   # report face_registered now, so the admin list is up to date
        return result
    except EnrollmentError as e:
        return _error(e)
    finally:
        photos.clear()


def _confirm_consent_with_cloud(emp_id: str, admin_id: int, consent: bool, identity: bool) -> None:
    """Office zone: consent flags live in the cloud. Send the two ticks (allow-listed fields
    only, no photo), then refresh the office copy of the employee from the answer."""
    from app.services import cloud_client, sync_office
    try:
        emp = cloud_client.call("POST", f"/internal/employees/{emp_id}/consent", json={
            "employee_id": emp_id, "consent_confirmed": bool(consent),
            "identity_checked": bool(identity), "actor_admin_id": admin_id})
    except cloud_client.CloudUnavailable:
        raise EnrollmentError("The admin portal cannot be reached, so consent cannot be confirmed. "
                              "Nothing was saved. Please try again shortly.", status=503)
    except cloud_client.CloudRefused as e:
        detail = (e.body or {}).get("detail") if isinstance(e.body, dict) else None
        raise EnrollmentError(detail or "The employee could not be found.", status=e.status)
    from app.core.database import get_db
    with get_db() as conn:
        sync_office._upsert_employee(conn, {"command_id": "", "type": "employee_upsert", **emp})


@face_router.post("/{employee_id}/face")
async def upload_face(
    employee_id: str,
    front: UploadFile | None = File(None),
    left: UploadFile | None = File(None),
    right: UploadFile | None = File(None),
    consent_confirmed: bool = Form(False),
    identity_checked: bool = Form(False),
    admin: dict = Depends(require_admin),
):
    """Register face data: front photo required, left and right optional."""
    return await _face(employee_id, front, left, right, consent_confirmed, identity_checked, admin, False)


@face_router.put("/{employee_id}/face")
async def replace_face(
    employee_id: str,
    front: UploadFile | None = File(None),
    left: UploadFile | None = File(None),
    right: UploadFile | None = File(None),
    consent_confirmed: bool = Form(False),
    identity_checked: bool = Form(False),
    admin: dict = Depends(require_admin),
):
    """Replace face data with new photos (FR16). The old template is overwritten."""
    return await _face(employee_id, front, left, right, consent_confirmed, identity_checked, admin, True)


class DeleteFaceIn(BaseModel):
    reason: str | None = None
    consent_withdrawn: bool = False


@router.delete("/{employee_id}/face")
def remove_face(employee_id: str, body: DeleteFaceIn | None = None, admin: dict = Depends(require_admin)):
    body = body or DeleteFaceIn()
    try:
        return delete_face(employee_id.strip().upper(), admin["id"], body.reason, body.consent_withdrawn)
    except EnrollmentError as e:
        return _error(e)


class DeactivateIn(BaseModel):
    reason: str | None = None


@router.delete("/{employee_id}")
def deactivate_employee(employee_id: str, body: DeactivateIn | None = None, admin: dict = Depends(require_admin)):
    """Employee left the company: hide them and delete their face data (API only)."""
    try:
        return employee_service.deactivate_employee(employee_id, admin["id"], (body or DeactivateIn()).reason)
    except EnrollmentError as e:
        return _error(e)
