# app/controller/internal.py
# FaceTrack hybrid split: cloud-api endpoints that only office-api may call (link-net, TLS,
# shared service token). Every body is checked against the allow-list
# (app/services/sync_contract.py); anything else is refused with 422.
import hmac

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse

from app.core.config import settings
from app.core.database import get_db
from app.services import auth_service, sync_cloud
from app.services.enrollment import EnrollmentError, record_consent_and_identity
from app.services.sync_contract import AUTH_CHECK_FIELDS, CONSENT_FIELDS, ContractError, check_keys


def require_service(authorization: str | None = Header(None)) -> None:
    expected = settings.sync_service_token
    given = (authorization or "").removeprefix("Bearer ").strip()
    if not expected or not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Service token required.")


router = APIRouter(prefix="/internal", tags=["Internal (office to cloud)"],
                   dependencies=[Depends(require_service)], include_in_schema=False)


def _refuse(e: Exception) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(e)})


@router.post("/events")
def receive_events(body: dict):
    try:
        events = body.get("events")
        if not isinstance(events, list) or set(body) != {"events"}:
            raise ContractError("body must be {\"events\": [...]}")
        return {"accepted": sync_cloud.receive_events(events)}
    except ContractError as e:
        return _refuse(e)


@router.get("/commands")
def list_commands(after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    return {"commands": sync_cloud.list_commands(after, limit)}


@router.post("/employees/{employee_id}/consent")
def confirm_consent(employee_id: str, body: dict):
    """The consent and identity ticks from the photo form, forwarded by the office before it
    processes any photo (DR8, DR9). Returns the employee's office copy."""
    try:
        check_keys(body, CONSENT_FIELDS, "consent")
        emp_id = employee_id.strip().upper()
        if (body["employee_id"] or "").strip().upper() != emp_id or not isinstance(body["actor_admin_id"], int):
            raise ContractError("consent: employee_id or actor_admin_id is wrong")
        record_consent_and_identity(emp_id, body["actor_admin_id"], bool(body["consent_confirmed"]),
                                    bool(body["identity_checked"]))
        with get_db() as conn:
            row = conn.execute("SELECT * FROM employees WHERE employee_id = ?", (emp_id,)).fetchone()
        return {"employee_id": row["employee_id"], "full_name": row["full_name"],
                "department": row["department"], "role": row["role"],
                "consent_status": row["consent_status"], "identity_checked": bool(row["identity_checked"]),
                "deleted": row["deleted_at"] is not None}
    except ContractError as e:
        return _refuse(e)
    except EnrollmentError as e:
        return JSONResponse(status_code=e.status, content={"detail": e.message})


@router.post("/auth/check")
def check_token(body: dict):
    """Is this admin JWT still valid (signature, not logged out, account unchanged)?"""
    try:
        check_keys(body, AUTH_CHECK_FIELDS, "auth check")
    except ContractError as e:
        return _refuse(e)
    user = auth_service.session_user(body["token"])
    if user is None:
        return JSONResponse(status_code=401, content={"detail": "Token not valid."})
    return {"user": user}

