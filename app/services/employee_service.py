# app/services/employee_service.py
# FaceTrack: employee details (DR1 to DR5) and the employee list (FR17).
import re


from app.core.config import DEPARTMENTS
from app.core.database import ROLES, IntegrityError, get_db, now_iso
from app.services import audit_service, sync_cloud
from app.services.enrollment import EnrollmentError

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
EMPLOYEE_ID_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{0,19}$")


def validate_details(employee_id: str, full_name: str, department: str,
                     work_email: str | None, role: str) -> dict:
    """Check registration fields. Returns cleaned values or raises EnrollmentError
    with a message per field (error prevention: say exactly what to fix)."""
    errors = {}
    emp_id = (employee_id or "").strip().upper()
    name = " ".join((full_name or "").split())
    email = (work_email or "").strip() or None
    if not emp_id:
        errors["employee_id"] = "Employee ID is required."
    elif not EMPLOYEE_ID_RE.match(emp_id):
        errors["employee_id"] = "Use letters, numbers and hyphens only (up to 20 characters)."
    if not name:
        errors["full_name"] = "Full name is required."
    if department not in DEPARTMENTS:
        errors["department"] = "Choose a department from the list."
    if email and not EMAIL_RE.match(email):
        errors["work_email"] = "Enter a valid email, for example name@company.com."
    if role not in ROLES:
        errors["role"] = "Role must be employee or admin."
    if errors:
        err = EnrollmentError("Please fix the highlighted fields.")
        err.fields = errors
        raise err
    return {"employee_id": emp_id, "full_name": name, "department": department,
            "work_email": email, "role": role}


def create_employee(employee_id: str, full_name: str, department: str,
                    work_email: str | None, role: str, admin_id: int) -> dict:
    """Register employee details (step 1 of FR9). Face photos come later."""
    clean = validate_details(employee_id, full_name, department, work_email, role)
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO employees (employee_id, full_name, department, work_email, role, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (clean["employee_id"], clean["full_name"], clean["department"],
                 clean["work_email"], clean["role"], now_iso()),
            )
            audit_service.log_action("register_employee", actor_admin_id=admin_id,
                                     target=clean["employee_id"], reason="Employee details saved", conn=conn)
            sync_cloud.queue_employee(conn, clean["employee_id"])   # hybrid: office copy
    except IntegrityError:
        err = EnrollmentError(f"Employee ID '{clean['employee_id']}' is already registered.", status=409)
        err.fields = {"employee_id": "This employee ID is already registered."}
        raise err
    return get_employee(clean["employee_id"])


def _public(row) -> dict:
    return {
        "employee_id": row["employee_id"], "full_name": row["full_name"],
        "department": row["department"], "work_email": row["work_email"], "role": row["role"],
        "face_status": row["face_status"], "consent_status": row["consent_status"],
        "consent_at": row["consent_at"], "identity_checked": bool(row["identity_checked"]),
        "is_demo": bool(row["is_demo"]), "created_at": row["created_at"],
    }


def get_employee(employee_id: str) -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM employees WHERE employee_id = ? AND deleted_at IS NULL",
                           (employee_id.strip().upper(),)).fetchone()
    if row is None:
        raise EnrollmentError(f"Employee '{employee_id}' not found.", status=404)
    return _public(row)


def list_employees(department: str | None = None) -> list[dict]:
    sql = "SELECT * FROM employees WHERE deleted_at IS NULL"
    params: list = []
    if department:
        sql += " AND department = ?"
        params.append(department)
    with get_db() as conn:
        return [_public(r) for r in conn.execute(sql + " ORDER BY full_name", params).fetchall()]


def deactivate_employee(employee_id: str, admin_id: int, reason: str | None = None) -> dict:
    """Mark an employee as left (deleted_at). Their face template is deleted at once
    (in the hybrid split, by a command to the office). Attendance history is kept."""
    from app.core import zone
    emp_id = (employee_id or "").strip().upper()
    with get_db() as conn:
        row = conn.execute("SELECT * FROM employees WHERE employee_id = ? AND deleted_at IS NULL",
                           (emp_id,)).fetchone()
        if row is None:
            raise EnrollmentError(f"Employee '{employee_id}' not found.", status=404)
        conn.execute("UPDATE employees SET deleted_at = ?, face_status = 'not_registered', "
                     "consent_status = 'not_given', consent_at = NULL, identity_checked = 0, "
                     "identity_checked_by = NULL WHERE employee_id = ?", (now_iso(), emp_id))
        if zone.has_face_data():
            from app.services.face_templates import delete_template
            delete_template(conn, emp_id)
        audit_service.log_action("delete_face_data", actor_admin_id=admin_id, target=emp_id,
                                 reason=reason or "Employee deactivated (left the company)", conn=conn)
        sync_cloud.queue_command(conn, "employee_deactivate", employee_id=emp_id)
    if zone.has_face_data():
        from app.services.face_recognizer import faceRecognizer
        faceRecognizer.reload()
    return {"employee_id": emp_id, "deactivated": True}
