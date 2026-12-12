import frappe
from frappe import _
from frappe.auth import LoginManager
from frappe.utils import cint, flt, getdate, now_datetime, nowdate
from frappe.utils.password import get_decrypted_password

from xerp_hr import __version__

HR_ROLES = {"HR Manager", "HR User"}
MIN_MOBILE_VERSION = "1.0.0"


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------


def _require_auth() -> str:
    user = frappe.session.user
    if not user or user == "Guest":
        frappe.throw(_("Authentication required."), frappe.AuthenticationError)
    return user


def _get_user_roles(user: str) -> list[str]:
    return sorted(set(frappe.get_roles(user)))


def _is_hr_user(roles: list[str]) -> bool:
    return bool(HR_ROLES.intersection(roles))


def _require_hr() -> str:
    user = _require_auth()
    roles = _get_user_roles(user)
    if not _is_hr_user(roles):
        frappe.throw(_("Access restricted to HR users."), frappe.PermissionError)
    return user


def _get_linked_employee(user: str) -> dict | None:
    emp = frappe.db.get_value(
        "Employee",
        {"user_id": user, "status": "Active"},
        [
            "name",
            "employee_name",
            "designation",
            "department",
            "company",
            "image",
            "status",
            "default_shift",
            "holiday_list",
        ],
        as_dict=True,
    )
    return emp


def _require_employee(user: str | None = None) -> dict:
    user = user or _require_auth()
    emp = _get_linked_employee(user)
    if not emp:
        frappe.throw(
            _("No active Employee record is linked to your account."),
            frappe.PermissionError,
        )
    return emp


def _get_user_profile(user: str) -> dict:
    doc = frappe.db.get_value(
        "User",
        user,
        ["name", "email", "full_name", "user_image"],
        as_dict=True,
    )
    return {
        "email": (doc.email if doc else user) or user,
        "full_name": (doc.full_name if doc else user) or user,
        "user_image": doc.user_image if doc else None,
    }


def _ensure_api_credentials(user: str) -> tuple[str, str]:
    user_doc = frappe.get_doc("User", user)
    updated = False

    if not user_doc.api_key:
        user_doc.api_key = frappe.generate_hash(length=15)
        updated = True

    api_secret = None
    if user_doc.api_secret:
        try:
            api_secret = get_decrypted_password("User", user, "api_secret", raise_exception=False)
        except Exception:
            api_secret = None

    if not api_secret:
        api_secret = frappe.generate_hash(length=15)
        user_doc.api_secret = api_secret
        updated = True

    if updated:
        user_doc.save(ignore_permissions=True)
        frappe.db.commit()

    return user_doc.api_key, api_secret


def _has_field(doctype: str, fieldname: str) -> bool:
    try:
        return frappe.get_meta(doctype).has_field(fieldname)
    except Exception:
        return False


def _serialize_checkin(row: dict) -> dict:
    return {
        "name": row.get("name"),
        "log_type": row.get("log_type"),
        "time": str(row.get("time")) if row.get("time") else None,
        "latitude": row.get("latitude"),
        "longitude": row.get("longitude"),
        "device_id": row.get("device_id"),
    }


def _get_active_workflow_states(doctype: str) -> tuple[str | None, list[str]]:
    """Return (workflow_state_field, [state_names]) for an active Workflow on doctype, if any."""
    wf = frappe.db.get_value(
        "Workflow",
        {"document_type": doctype, "is_active": 1},
        ["name", "workflow_state_field"],
        as_dict=True,
    )
    if not wf:
        return None, []
    states = frappe.get_all(
        "Workflow Document State",
        filters={"parent": wf.name},
        pluck="state",
    )
    return wf.workflow_state_field or "workflow_state", states


def _serialize_leave(row: dict) -> dict:
    wf_state = row.get("workflow_state")
    status = row.get("status") or "Open"
    if wf_state in {"Withdrawn", "Cancelled"} and status == "Open":
        status = "Cancelled"
    return {
        "name": row.get("name"),
        "employee": row.get("employee"),
        "employee_name": row.get("employee_name"),
        "department": row.get("department"),
        "leave_type": row.get("leave_type"),
        "from_date": str(row.get("from_date")) if row.get("from_date") else None,
        "to_date": str(row.get("to_date")) if row.get("to_date") else None,
        "total_leave_days": flt(row.get("total_leave_days")),
        "half_day": cint(row.get("half_day")),
        "half_day_date": str(row.get("half_day_date")) if row.get("half_day_date") else None,
        "status": status,
        "workflow_state": wf_state,
        "description": row.get("description"),
        "posting_date": str(row.get("posting_date")) if row.get("posting_date") else None,
        "leave_approver": row.get("leave_approver"),
        "leave_approver_name": row.get("leave_approver_name"),
        "docstatus": cint(row.get("docstatus")),
    }


def _resolve_attendance_request_status(row: dict) -> str:
    custom_status = row.get("xcode_approval_status")
    docstatus = cint(row.get("docstatus"))
    if docstatus == 2:
        return "Cancelled"
    if docstatus == 1:
        return "Approved"
    if custom_status in {"Open", "Approved", "Rejected", "Cancelled"}:
        return custom_status
    return "Open"


def _serialize_attendance_request(row: dict) -> dict:
    return {
        "name": row.get("name"),
        "employee": row.get("employee"),
        "employee_name": row.get("employee_name"),
        "department": row.get("department"),
        "from_date": str(row.get("from_date")) if row.get("from_date") else None,
        "to_date": str(row.get("to_date")) if row.get("to_date") else None,
        "half_day": cint(row.get("half_day")),
        "half_day_date": str(row.get("half_day_date")) if row.get("half_day_date") else None,
        "reason": row.get("reason"),
        "explanation": row.get("explanation"),
        "status": _resolve_attendance_request_status(row),
        "docstatus": cint(row.get("docstatus")),
        "creation": str(row.get("creation")) if row.get("creation") else None,
    }


def _compute_leave_balances_for_date(employee: str, target_date: str) -> list[dict]:
    alloc_dates = {}
    for row in frappe.get_all(
        "Leave Allocation",
        filters={
            "employee": employee,
            "docstatus": 1,
            "from_date": ["<=", target_date],
            "to_date": [">=", target_date],
        },
        fields=["leave_type", "from_date", "to_date"],
    ):
        alloc_dates[row.leave_type] = {
            "from_date": str(row.from_date) if row.from_date else None,
            "to_date": str(row.to_date) if row.to_date else None,
        }

    # Preferred: Use official HRMS leave calculation
    try:
        from hrms.hr.doctype.leave_application.leave_application import get_leave_details

        details = get_leave_details(employee, target_date)
        allocation_map = details.get("leave_allocation") or {}
        if allocation_map:
            balances = []
            for leave_type, info in allocation_map.items():
                dates = alloc_dates.get(leave_type, {})
                balances.append(
                    {
                        "leave_type": leave_type,
                        "total_allocated": flt(info.get("total_leaves")),
                        "used": flt(info.get("leaves_taken")),
                        "pending": flt(info.get("leaves_pending_approval")),
                        "remaining": flt(info.get("remaining_leaves")),
                        "from_date": dates.get("from_date"),
                        "to_date": dates.get("to_date"),
                        "is_lwp": False,
                    }
                )
            return sorted(balances, key=lambda item: item["leave_type"])
    except Exception:
        pass

    # Fallback: Direct query on submitted Leave Allocations covering target_date
    allocations = frappe.get_all(
        "Leave Allocation",
        filters={
            "employee": employee,
            "docstatus": 1,
            "from_date": ["<=", target_date],
            "to_date": [">=", target_date],
        },
        fields=["leave_type", "total_leaves_allocated", "from_date", "to_date"],
    )
    results = []
    for alloc in allocations:
        used = flt(
            frappe.db.sql(
                """
                SELECT COALESCE(SUM(total_leave_days), 0)
                FROM `tabLeave Application`
                WHERE employee = %s AND leave_type = %s
                  AND status = 'Approved' AND docstatus = 1
                  AND from_date <= %s AND to_date >= %s
                """,
                (employee, alloc.leave_type, alloc.to_date, alloc.from_date),
            )[0][0]
        )
        pending = flt(
            frappe.db.sql(
                """
                SELECT COALESCE(SUM(total_leave_days), 0)
                FROM `tabLeave Application`
                WHERE employee = %s AND leave_type = %s
                  AND status = 'Open' AND docstatus = 0
                """,
                (employee, alloc.leave_type),
            )[0][0]
        )
        total = flt(alloc.total_leaves_allocated)
        results.append(
            {
                "leave_type": alloc.leave_type,
                "total_allocated": total,
                "used": used,
                "pending": pending,
                "remaining": max(0.0, total - used),
                "from_date": str(alloc.from_date) if alloc.from_date else None,
                "to_date": str(alloc.to_date) if alloc.to_date else None,
                "is_lwp": False,
            }
        )
    return sorted(results, key=lambda item: item["leave_type"])


def _get_employee_leave_balances(employee: str, date: str | None = None, strict: bool = False) -> list[dict]:
    target_date = str(getdate(date) if date else getdate(nowdate()))
    balances = _compute_leave_balances_for_date(employee, target_date)

    # When not in strict mode, fall back to the nearest upcoming/latest allocation
    # period if today has no active allocations.
    if not balances and not strict:
        upcoming = frappe.get_all(
            "Leave Allocation",
            filters={
                "employee": employee,
                "docstatus": 1,
                "from_date": [">", target_date],
            },
            fields=["from_date"],
            order_by="from_date asc",
            limit_page_length=1,
        )
        if upcoming:
            balances = _compute_leave_balances_for_date(employee, str(upcoming[0].from_date))
        else:
            latest = frappe.get_all(
                "Leave Allocation",
                filters={"employee": employee, "docstatus": 1},
                fields=["from_date"],
                order_by="to_date desc",
                limit_page_length=1,
            )
            if latest:
                balances = _compute_leave_balances_for_date(employee, str(latest[0].from_date))

    # Also include Leave Without Pay (LWP) types that don't require Leave Allocation
    existing_types = {b["leave_type"] for b in balances}
    lwp_types = frappe.get_all("Leave Type", filters={"is_lwp": 1}, pluck="name")
    for lt in lwp_types:
        if lt not in existing_types:
            balances.append(
                {
                    "leave_type": lt,
                    "total_allocated": 0.0,
                    "used": 0.0,
                    "pending": 0.0,
                    "remaining": 0.0,
                    "from_date": None,
                    "to_date": None,
                    "is_lwp": True,
                }
            )

    return sorted(balances, key=lambda item: item["leave_type"])


def _get_today_checkins_for_employee(employee: str) -> list[dict]:
    today = nowdate()
    fields = ["name", "log_type", "time", "device_id"]
    if _has_field("Employee Checkin", "latitude"):
        fields.append("latitude")
    if _has_field("Employee Checkin", "longitude"):
        fields.append("longitude")

    logs = frappe.get_all(
        "Employee Checkin",
        filters={
            "employee": employee,
            "time": ["between", [f"{today} 00:00:00", f"{today} 23:59:59"]],
        },
        fields=fields,
        order_by="time asc",
    )
    return [_serialize_checkin(log) for log in logs]


def _get_team_attendance_summary(from_date: str, to_date: str) -> dict:
    rows = frappe.get_all(
        "Attendance",
        filters={
            "docstatus": 1,
            "attendance_date": ["between", [from_date, to_date]],
        },
        fields=["status", "late_entry"],
    )
    summary = {
        "present": 0,
        "absent": 0,
        "on_leave": 0,
        "half_day": 0,
        "wfh": 0,
        "late": 0,
        "total": frappe.db.count("Employee", {"status": "Active"}),
    }
    for r in rows:
        st = (r.status or "").strip()
        if st == "Present":
            summary["present"] += 1
        elif st == "Absent":
            summary["absent"] += 1
        elif st == "On Leave":
            summary["on_leave"] += 1
        elif st == "Half Day":
            summary["half_day"] += 1
        elif st == "Work From Home":
            summary["wfh"] += 1
            summary["present"] += 1
        if cint(r.late_entry):
            summary["late"] += 1
    return summary


# ---------------------------------------------------------------------------
# A. Compatibility & Authentication
# ---------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True)
def check_app_status():
    """Public compatibility gate verified by Xcode HR before completing login."""
    return {
        "installed": True,
        "app_name": "xerp_hr",
        "app_version": __version__,
        "min_mobile_version": MIN_MOBILE_VERSION,
        "features": {
            "gps_checkin": True,
            "attendance_requests": True,
            "hr_approvals": True,
        },
        "server_time": str(now_datetime()),
    }


@frappe.whitelist(allow_guest=True)
def login(usr: str, pwd: str):
    """Authenticate user, validate Employee/HR role gate, and return API token + context."""
    if not usr or not pwd:
        frappe.throw(_("Username and password are required."), frappe.AuthenticationError)

    try:
        login_manager = LoginManager()
        login_manager.authenticate(user=usr, pwd=pwd)
        login_manager.post_login()
    except frappe.AuthenticationError:
        frappe.clear_messages()
        frappe.local.response["http_status_code"] = 401
        frappe.throw(_("Invalid username or password."), frappe.AuthenticationError)

    user = frappe.session.user
    roles = _get_user_roles(user)
    is_hr = _is_hr_user(roles)
    employee = _get_linked_employee(user)

    if not is_hr and not employee:
        frappe.local.login_manager.logout()
        frappe.local.response["http_status_code"] = 403
        return {
            "user": _get_user_profile(user),
            "roles": roles,
            "is_hr": False,
            "employee": None,
        }

    api_key, api_secret = _ensure_api_credentials(user)

    return {
        "api_key": api_key,
        "api_secret": api_secret,
        "user": _get_user_profile(user),
        "roles": roles,
        "is_hr": is_hr,
        "employee": employee,
    }


@frappe.whitelist()
def get_user_context():
    """Return refreshed profile, roles, HR flag, and active linked Employee."""
    user = _require_auth()
    roles = _get_user_roles(user)
    return {
        "user": _get_user_profile(user),
        "roles": roles,
        "is_hr": _is_hr_user(roles),
        "employee": _get_linked_employee(user),
    }


@frappe.whitelist()
def logout():
    """Log out active session cleanly."""
    if hasattr(frappe.local, "login_manager") and frappe.local.login_manager:
        try:
            frappe.local.login_manager.logout()
        except Exception:
            pass
    return {"ok": True}


# ---------------------------------------------------------------------------
# B. Home Dashboard
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_dashboard_summary():
    """Aggregated payload for the Xcode HR Home Dashboard."""
    user = _require_auth()
    roles = _get_user_roles(user)
    is_hr = _is_hr_user(roles)
    employee = _get_linked_employee(user)

    today_status = "NOT_IN"
    first_in = None
    last_out = None
    last_log_type = None
    today_logs = []
    leave_balances = []

    if employee:
        today_logs = _get_today_checkins_for_employee(employee["name"])
        if today_logs:
            in_logs = [l for l in today_logs if l["log_type"] == "IN"]
            out_logs = [l for l in today_logs if l["log_type"] == "OUT"]
            first_in = in_logs[0]["time"] if in_logs else None
            last_out = out_logs[-1]["time"] if out_logs else None
            last_log_type = today_logs[-1]["log_type"]
            today_status = "CHECKED_IN" if last_log_type == "IN" else "CHECKED_OUT"

        leave_balances = _get_employee_leave_balances(employee["name"])

    hr_summary = None
    if is_hr:
        pending_leaves = frappe.db.count("Leave Application", {"status": "Open", "docstatus": 0})

        if _has_field("Attendance Request", "xcode_approval_status"):
            pending_requests = frappe.db.count(
                "Attendance Request",
                {"docstatus": 0, "xcode_approval_status": ["in", ["Open", "", None]]},
            )
        else:
            pending_requests = frappe.db.count("Attendance Request", {"docstatus": 0})

        today = nowdate()
        hr_summary = {
            "pending_leaves": pending_leaves,
            "pending_attendance_requests": pending_requests,
            "team_today": _get_team_attendance_summary(today, today),
        }

    return {
        "today_status": today_status,
        "first_in": first_in,
        "last_out": last_out,
        "last_log_type": last_log_type,
        "today_logs": list(reversed(today_logs)),
        "leave_balances": leave_balances,
        "hr_summary": hr_summary,
    }


# ---------------------------------------------------------------------------
# C. Check-In / Check-Out & My Attendance
# ---------------------------------------------------------------------------


@frappe.whitelist()
def create_checkin(
    log_type: str,
    time: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    device_id: str | None = None,
):
    """Create an Employee Checkin (IN / OUT) with optional GPS coordinates."""
    emp = _require_employee()
    log_type = (log_type or "").upper().strip()
    if log_type not in {"IN", "OUT"}:
        frappe.throw(_("Invalid log type. Must be IN or OUT."))

    doc_data = {
        "doctype": "Employee Checkin",
        "employee": emp["name"],
        "log_type": log_type,
        "time": time or now_datetime(),
        "device_id": device_id or "xerp-hr-mobile",
    }

    if latitude is not None and _has_field("Employee Checkin", "latitude"):
        doc_data["latitude"] = flt(latitude)
    if longitude is not None and _has_field("Employee Checkin", "longitude"):
        doc_data["longitude"] = flt(longitude)

    doc = frappe.get_doc(doc_data)
    doc.insert(ignore_permissions=True)
    frappe.db.commit()

    return _serialize_checkin(doc.as_dict())


@frappe.whitelist()
def get_my_checkins(from_date: str | None = None, to_date: str | None = None):
    """Return Employee Checkin logs for the current employee in date range."""
    emp = _require_employee()
    start = str(getdate(from_date)) if from_date else nowdate()
    end = str(getdate(to_date)) if to_date else nowdate()

    fields = ["name", "log_type", "time", "device_id"]
    if _has_field("Employee Checkin", "latitude"):
        fields.append("latitude")
    if _has_field("Employee Checkin", "longitude"):
        fields.append("longitude")

    logs = frappe.get_all(
        "Employee Checkin",
        filters={
            "employee": emp["name"],
            "time": ["between", [f"{start} 00:00:00", f"{end} 23:59:59"]],
        },
        fields=fields,
        order_by="time desc",
    )
    return [_serialize_checkin(row) for row in logs]


@frappe.whitelist()
def get_my_attendance(from_date: str | None = None, to_date: str | None = None):
    """Return Attendance summary and daily records for the current employee."""
    emp = _require_employee()
    start = str(getdate(from_date)) if from_date else nowdate()
    end = str(getdate(to_date)) if to_date else nowdate()

    records = frappe.get_all(
        "Attendance",
        filters={
            "employee": emp["name"],
            "docstatus": 1,
            "attendance_date": ["between", [start, end]],
        },
        fields=[
            "name",
            "employee",
            "employee_name",
            "attendance_date",
            "status",
            "in_time",
            "out_time",
            "working_hours",
            "late_entry",
            "early_exit",
            "shift",
            "leave_type",
        ],
        order_by="attendance_date desc",
    )

    summary = {"present": 0, "absent": 0, "on_leave": 0, "half_day": 0, "wfh": 0}
    serialized = []
    for r in records:
        st = (r.status or "").strip()
        if st == "Present":
            summary["present"] += 1
        elif st == "Absent":
            summary["absent"] += 1
        elif st == "On Leave":
            summary["on_leave"] += 1
        elif st == "Half Day":
            summary["half_day"] += 1
        elif st == "Work From Home":
            summary["wfh"] += 1
            summary["present"] += 1

        serialized.append(
            {
                "name": r.name,
                "employee": r.employee,
                "employee_name": r.employee_name,
                "attendance_date": str(r.attendance_date),
                "status": r.status,
                "in_time": str(r.in_time) if r.in_time else None,
                "out_time": str(r.out_time) if r.out_time else None,
                "working_hours": flt(r.working_hours) if r.working_hours is not None else None,
                "late_entry": cint(r.late_entry),
                "early_exit": cint(r.early_exit),
                "shift": r.shift,
                "leave_type": r.leave_type,
            }
        )

    return {"summary": summary, "records": serialized}


# ---------------------------------------------------------------------------
# D. Leave Applications (Employee Self-Service)
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_leave_periods():
    """Return available Leave Allocation period years for the logged-in employee."""
    emp = _require_employee()
    today = getdate(nowdate())
    periods_by_year = {}

    allocs = frappe.get_all(
        "Leave Allocation",
        filters={"employee": emp["name"], "docstatus": 1},
        fields=["from_date", "to_date"],
        order_by="from_date asc",
    )
    for row in allocs:
        if not row.from_date:
            continue
        yr = getdate(row.from_date).year
        if yr not in periods_by_year:
            periods_by_year[yr] = {
                "year": yr,
                "from_date": str(row.from_date),
                "to_date": str(row.to_date) if row.to_date else f"{yr}-12-31",
                "has_allocations": True,
            }

    if today.year not in periods_by_year:
        periods_by_year[today.year] = {
            "year": today.year,
            "from_date": f"{today.year}-01-01",
            "to_date": f"{today.year}-12-31",
            "has_allocations": False,
        }

    return [periods_by_year[yr] for yr in sorted(periods_by_year.keys())]


@frappe.whitelist()
def get_leave_balances(date: str | None = None, strict: int = 0):
    """Return leave balances by Leave Type for the logged-in employee."""
    emp = _require_employee()
    return _get_employee_leave_balances(emp["name"], date=date, strict=bool(cint(strict)))


@frappe.whitelist()
def get_my_leave_applications(status: str | None = None, limit: int = 50, offset: int = 0):
    """Return Leave Applications for the logged-in employee."""
    emp = _require_employee()
    filters = {"employee": emp["name"]}
    if status and status != "All":
        filters["status"] = status

    fields = [
        "name",
        "employee",
        "employee_name",
        "department",
        "leave_type",
        "from_date",
        "to_date",
        "total_leave_days",
        "half_day",
        "half_day_date",
        "status",
        "description",
        "posting_date",
        "leave_approver",
        "leave_approver_name",
        "docstatus",
    ]
    if _has_field("Leave Application", "workflow_state"):
        fields.append("workflow_state")

    rows = frappe.get_all(
        "Leave Application",
        filters=filters,
        fields=fields,
        order_by="creation desc",
        limit_page_length=cint(limit) or 50,
        limit_start=cint(offset) or 0,
    )
    return [_serialize_leave(r) for r in rows]


@frappe.whitelist()
def create_leave_application(
    leave_type: str,
    from_date: str,
    to_date: str,
    half_day: int = 0,
    half_day_date: str | None = None,
    description: str | None = None,
):
    """Create a new Open Leave Application for the logged-in employee."""
    emp = _require_employee()
    if not leave_type:
        frappe.throw(_("Leave Type is required."))

    is_half = cint(half_day)
    doc = frappe.get_doc(
        {
            "doctype": "Leave Application",
            "employee": emp["name"],
            "company": emp["company"],
            "leave_type": leave_type,
            "from_date": getdate(from_date),
            "to_date": getdate(to_date),
            "half_day": is_half,
            "half_day_date": getdate(half_day_date) if is_half and half_day_date else None,
            "description": description or "",
            "status": "Open",
        }
    )
    doc.insert(ignore_permissions=True)

    # If the site uses a Workflow on Leave Application with "Submit for Approval",
    # automatically transition out of Draft so approvers receive it immediately.
    wf_field, _states = _get_active_workflow_states("Leave Application")
    if wf_field:
        try:
            from frappe.model.workflow import apply_workflow

            apply_workflow(doc, "Submit for Approval")
            doc.reload()
        except Exception:
            pass

    frappe.db.commit()
    return _serialize_leave(doc.as_dict())


@frappe.whitelist()
def submit_leave_application(name: str):
    """Submit a Draft or Returned Leave Application into the active Workflow approval chain."""
    emp = _require_employee()
    doc = frappe.get_doc("Leave Application", name)

    if doc.employee != emp["name"]:
        frappe.throw(_("You can only submit your own leave applications."), frappe.PermissionError)

    if doc.status != "Open":
        frappe.throw(_("Only Open leave applications can be submitted for approval."))

    wf_field, _states = _get_active_workflow_states("Leave Application")
    if wf_field and _has_field("Leave Application", wf_field):
        current_state = getattr(doc, wf_field, None)
        action = "Resubmit" if current_state == "Returned for Modification" else "Submit for Approval"
        from frappe.model.workflow import apply_workflow

        apply_workflow(doc, action)
        doc.reload()
        frappe.db.commit()

    return _serialize_leave(doc.as_dict())


@frappe.whitelist()
def cancel_leave_application(name: str):
    """Allow an employee to cancel/withdraw their own Open Leave Application (Workflow-aware)."""
    emp = _require_employee()
    doc = frappe.get_doc("Leave Application", name)

    if doc.employee != emp["name"]:
        frappe.throw(_("You can only cancel your own leave applications."), frappe.PermissionError)

    if doc.status != "Open":
        frappe.throw(_("Only Open leave applications can be cancelled."))

    wf_field, wf_states = _get_active_workflow_states("Leave Application")

    if doc.docstatus == 1:
        doc.flags.ignore_permissions = True
        doc.cancel()
    else:
        doc.db_set("status", "Cancelled", update_modified=True)
        if wf_field and _has_field("Leave Application", wf_field):
            target_wf_state = None
            for candidate in ("Withdrawn", "Cancelled"):
                if candidate in wf_states:
                    target_wf_state = candidate
                    break
            if target_wf_state:
                doc.db_set(wf_field, target_wf_state, update_modified=True)
        if _has_field("Leave Application", "custom_current_approver"):
            doc.db_set("custom_current_approver", None, update_modified=True)

    frappe.db.commit()
    return {"name": doc.name, "status": "Cancelled"}


# ---------------------------------------------------------------------------
# E. Attendance Requests (Employee Self-Service)
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_my_attendance_requests(status: str | None = None, limit: int = 50, offset: int = 0):
    """Return Attendance Requests for the logged-in employee."""
    emp = _require_employee()
    fields = [
        "name",
        "employee",
        "employee_name",
        "department",
        "from_date",
        "to_date",
        "half_day",
        "half_day_date",
        "reason",
        "explanation",
        "docstatus",
        "creation",
    ]
    if _has_field("Attendance Request", "xcode_approval_status"):
        fields.append("xcode_approval_status")

    rows = frappe.get_all(
        "Attendance Request",
        filters={"employee": emp["name"]},
        fields=fields,
        order_by="creation desc",
        limit_page_length=cint(limit) or 50,
        limit_start=cint(offset) or 0,
    )
    serialized = [_serialize_attendance_request(r) for r in rows]
    if status and status != "All":
        serialized = [item for item in serialized if item["status"] == status]
    return serialized


@frappe.whitelist()
def create_attendance_request(
    from_date: str,
    to_date: str,
    reason: str,
    half_day: int = 0,
    half_day_date: str | None = None,
    explanation: str | None = None,
):
    """Create a new Open Attendance Request for the logged-in employee."""
    emp = _require_employee()
    is_half = cint(half_day)

    doc_data = {
        "doctype": "Attendance Request",
        "employee": emp["name"],
        "company": emp["company"],
        "from_date": getdate(from_date),
        "to_date": getdate(to_date),
        "half_day": is_half,
        "half_day_date": getdate(half_day_date) if is_half and half_day_date else None,
        "reason": reason,
        "explanation": explanation or "",
    }
    if _has_field("Attendance Request", "xcode_approval_status"):
        doc_data["xcode_approval_status"] = "Open"

    doc = frappe.get_doc(doc_data)
    doc.insert(ignore_permissions=True)
    frappe.db.commit()
    return _serialize_attendance_request(doc.as_dict())


@frappe.whitelist()
def cancel_attendance_request(name: str):
    """Allow an employee to cancel their own Open Attendance Request."""
    emp = _require_employee()
    doc = frappe.get_doc("Attendance Request", name)

    if doc.employee != emp["name"]:
        frappe.throw(_("You can only cancel your own attendance requests."), frappe.PermissionError)

    current_status = _resolve_attendance_request_status(doc.as_dict())
    if current_status != "Open":
        frappe.throw(_("Only Open attendance requests can be cancelled."))

    if doc.docstatus == 1:
        doc.flags.ignore_permissions = True
        doc.cancel()
    elif _has_field("Attendance Request", "xcode_approval_status"):
        doc.db_set("xcode_approval_status", "Cancelled", update_modified=True)
    else:
        doc.delete(ignore_permissions=True)

    frappe.db.commit()
    return {"name": doc.name, "status": "Cancelled"}


# ---------------------------------------------------------------------------
# F. HR Management & Approvals (HR Manager / HR User Only)
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_hr_team_attendance(
    from_date: str | None = None,
    to_date: str | None = None,
    status: str | None = None,
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
):
    """HR view of team attendance with summary counts, date range, status, and employee search."""
    _require_hr()
    start = str(getdate(from_date)) if from_date else nowdate()
    end = str(getdate(to_date)) if to_date else nowdate()

    summary = _get_team_attendance_summary(start, end)

    filters = {
        "docstatus": 1,
        "attendance_date": ["between", [start, end]],
    }
    if status and status != "All":
        filters["status"] = status

    or_filters = None
    if search and search.strip():
        q = f"%{search.strip()}%"
        or_filters = [
            ["employee_name", "like", q],
            ["employee", "like", q],
            ["department", "like", q],
        ]

    rows = frappe.get_all(
        "Attendance",
        filters=filters,
        or_filters=or_filters,
        fields=[
            "name",
            "employee",
            "employee_name",
            "department",
            "attendance_date",
            "status",
            "in_time",
            "out_time",
            "working_hours",
            "late_entry",
            "early_exit",
            "shift",
        ],
        order_by="attendance_date desc, employee_name asc",
        limit_page_length=cint(limit) or 100,
        limit_start=cint(offset) or 0,
    )

    records = [
        {
            "name": r.name,
            "employee": r.employee,
            "employee_name": r.employee_name,
            "department": r.department,
            "attendance_date": str(r.attendance_date),
            "status": r.status,
            "in_time": str(r.in_time) if r.in_time else None,
            "out_time": str(r.out_time) if r.out_time else None,
            "working_hours": flt(r.working_hours) if r.working_hours is not None else None,
            "late_entry": cint(r.late_entry),
            "early_exit": cint(r.early_exit),
            "shift": r.shift,
        }
        for r in rows
    ]

    return {"summary": summary, "records": records}


@frappe.whitelist()
def get_hr_leave_applications(
    status: str | None = None,
    search: str | None = None,
    leave_type: str | None = None,
    limit: int = 100,
    offset: int = 0,
):
    """HR view of all employee Leave Applications."""
    _require_hr()
    filters = {}
    if status and status != "All":
        filters["status"] = status
    if leave_type:
        filters["leave_type"] = leave_type

    or_filters = None
    if search and search.strip():
        q = f"%{search.strip()}%"
        or_filters = [
            ["employee_name", "like", q],
            ["employee", "like", q],
            ["department", "like", q],
        ]

    fields = [
        "name",
        "employee",
        "employee_name",
        "department",
        "leave_type",
        "from_date",
        "to_date",
        "total_leave_days",
        "half_day",
        "half_day_date",
        "status",
        "description",
        "posting_date",
        "leave_approver",
        "leave_approver_name",
        "docstatus",
    ]
    if _has_field("Leave Application", "workflow_state"):
        fields.append("workflow_state")

    rows = frappe.get_all(
        "Leave Application",
        filters=filters,
        or_filters=or_filters,
        fields=fields,
        order_by="creation desc",
        limit_page_length=cint(limit) or 100,
        limit_start=cint(offset) or 0,
    )
    return [_serialize_leave(r) for r in rows]


@frappe.whitelist()
def action_leave_application(name: str, action: str, note: str | None = None):
    """Approve or reject an Open Leave Application as HR (Workflow-aware)."""
    _require_hr()
    action = (action or "").lower().strip()
    if action not in {"approve", "reject"}:
        frappe.throw(_("Invalid action. Must be approve or reject."))

    doc = frappe.get_doc("Leave Application", name)
    if doc.status != "Open":
        frappe.throw(_("This leave application is no longer Open."))

    target_status = "Approved" if action == "approve" else "Rejected"
    if note and _has_field("Leave Application", "xcode_reviewer_note"):
        doc.xcode_reviewer_note = note

    wf_field, wf_states = _get_active_workflow_states("Leave Application")
    doc.status = target_status
    if wf_field and target_status in wf_states and _has_field("Leave Application", wf_field):
        setattr(doc, wf_field, target_status)

    doc.flags.ignore_permissions = True
    doc.save()
    if doc.docstatus == 0:
        doc.submit()

    if note:
        doc.add_comment("Comment", text=f"HR {doc.status}: {note}")

    frappe.db.commit()
    return _serialize_leave(doc.as_dict())


@frappe.whitelist()
def get_hr_attendance_requests(
    status: str | None = None,
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
):
    """HR view of all employee Attendance Requests."""
    _require_hr()
    fields = [
        "name",
        "employee",
        "employee_name",
        "department",
        "from_date",
        "to_date",
        "half_day",
        "half_day_date",
        "reason",
        "explanation",
        "docstatus",
        "creation",
    ]
    if _has_field("Attendance Request", "xcode_approval_status"):
        fields.append("xcode_approval_status")

    or_filters = None
    if search and search.strip():
        q = f"%{search.strip()}%"
        or_filters = [
            ["employee_name", "like", q],
            ["employee", "like", q],
            ["department", "like", q],
        ]

    rows = frappe.get_all(
        "Attendance Request",
        or_filters=or_filters,
        fields=fields,
        order_by="creation desc",
        limit_page_length=cint(limit) or 100,
        limit_start=cint(offset) or 0,
    )
    serialized = [_serialize_attendance_request(r) for r in rows]
    if status and status != "All":
        serialized = [item for item in serialized if item["status"] == status]
    return serialized


@frappe.whitelist()
def action_attendance_request(name: str, action: str, note: str | None = None):
    """Approve (submit) or reject an Open Attendance Request as HR."""
    _require_hr()
    action = (action or "").lower().strip()
    if action not in {"approve", "reject"}:
        frappe.throw(_("Invalid action. Must be approve or reject."))

    doc = frappe.get_doc("Attendance Request", name)
    current_status = _resolve_attendance_request_status(doc.as_dict())
    if current_status != "Open":
        frappe.throw(_("This attendance request is no longer Open."))

    doc.flags.ignore_permissions = True
    if note and _has_field("Attendance Request", "xcode_reviewer_note"):
        doc.xcode_reviewer_note = note

    if action == "approve":
        if _has_field("Attendance Request", "xcode_approval_status"):
            doc.xcode_approval_status = "Approved"
        doc.save()
        if doc.docstatus == 0:
            doc.submit()
    else:
        if _has_field("Attendance Request", "xcode_approval_status"):
            doc.xcode_approval_status = "Rejected"
        doc.save()

    if note:
        label = "Approved" if action == "approve" else "Rejected"
        doc.add_comment("Comment", text=f"HR {label}: {note}")

    frappe.db.commit()
    return _serialize_attendance_request(doc.as_dict())
