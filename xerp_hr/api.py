import base64

import frappe
from frappe import _
from frappe.auth import LoginManager
from frappe.utils import add_days, cint, flt, getdate, now_datetime, nowdate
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
    if emp is None:
        frappe.throw(
            _("No active Employee record is linked to your account."),
            frappe.PermissionError,
        )
        raise frappe.PermissionError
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


def _notify_users(
    recipients: list[str],
    subject: str,
    document_type: str,
    document_name: str,
    exclude_user: str | None = None,
):
    """Create Frappe Desk bell Notification Log entries (local system notifications)."""
    seen = set()
    for user in recipients:
        if not user or user in ("Guest", exclude_user) or user in seen:
            continue
        seen.add(user)
        try:
            frappe.get_doc(
                {
                    "doctype": "Notification Log",
                    "for_user": user,
                    "from_user": frappe.session.user,
                    "type": "Alert",
                    "document_type": document_type,
                    "document_name": document_name,
                    "subject": subject,
                }
            ).insert(ignore_permissions=True)
        except Exception:
            pass


def _notify_hr_users(
    subject: str,
    document_type: str,
    document_name: str,
    exclude_user: str | None = None,
):
    """Notify all enabled users holding HR Manager or HR User roles via Notification Log."""
    hr_users = frappe.get_all(
        "Has Role",
        filters={"role": ["in", list(HR_ROLES)], "parenttype": "User"},
        pluck="parent",
    )
    if not hr_users:
        return
    enabled_hr_users = frappe.get_all(
        "User",
        filters={"name": ["in", list(set(hr_users))], "enabled": 1},
        pluck="name",
    )
    _notify_users(enabled_hr_users, subject, document_type, document_name, exclude_user=exclude_user)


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


def _compute_approvals_given(row: dict) -> int:
    """
    Derive the exact number of approvals completed from the non-empty approver chain
    and custom_current_approver — never from the workflow_state label, so auto-skipped
    empty approver slots (e.g. no Line Manager) still report 0 approvals.
    """
    wf_state = row.get("workflow_state") or ""
    if cint(row.get("docstatus")) == 1 or wf_state == "Approved":
        chain = [
            row.get(f)
            for f in ("custom_approver_1", "custom_approver_2", "custom_approver_3", "custom_approver_4")
            if row.get(f)
        ]
        return len(chain) if chain else 1

    if wf_state in {"Draft", "Returned for Modification", ""}:
        return 0

    chain = [
        row.get(f)
        for f in ("custom_approver_1", "custom_approver_2", "custom_approver_3", "custom_approver_4")
        if row.get(f)
    ]
    current = row.get("custom_current_approver")
    if chain and current and current in chain:
        return chain.index(current)

    return 0


def _is_within_one_day_of_start(from_date) -> bool:
    """True once today >= from_date - 1 day (cancel/withdraw locked per §5)."""
    if not from_date:
        return False
    return getdate(nowdate()) >= getdate(add_days(getdate(from_date), -1))


def _compute_employee_leave_action(row: dict, approvals_given: int) -> tuple[str | None, bool]:
    """
    Return (allowed_action, locked_by_date_rule) per §5 state machine:
      - Rejected / Cancelled / Withdrawn / docstatus=2 -> None
      - Approved (docstatus=1) -> 'cancel' (if today < from_date - 1 day)
      - docstatus=0 & approvals_given == 0 -> 'delete' (no time limit)
      - docstatus=0 & approvals_given >= 1 -> 'withdraw' (if today < from_date - 1 day)
    """
    docstatus = cint(row.get("docstatus"))
    wf_state = row.get("workflow_state") or ""
    status = row.get("status") or "Open"

    if docstatus == 2 or wf_state in {"Rejected", "Cancelled", "Withdrawn"} or status in {"Rejected", "Cancelled"}:
        return None, False

    locked = _is_within_one_day_of_start(row.get("from_date"))

    if docstatus == 1 or wf_state == "Approved" or status == "Approved":
        return (None, True) if locked else ("cancel", False)

    if approvals_given >= 1:
        return (None, True) if locked else ("withdraw", False)

    return "delete", False


def _serialize_leave(row: dict, current_user: str | None = None) -> dict:
    wf_state = row.get("workflow_state")
    status = row.get("status") or "Open"
    if wf_state in {"Withdrawn", "Cancelled"} and status == "Open":
        status = "Cancelled"

    approvals_given = _compute_approvals_given(row)
    employee_action, locked_by_date = _compute_employee_leave_action(row, approvals_given)

    can_approve = False
    if current_user and cint(row.get("docstatus")) == 0 and status == "Open":
        cur_approver = row.get("custom_current_approver")
        if cur_approver:
            can_approve = cur_approver == current_user or current_user == "Administrator"
        else:
            can_approve = _is_hr_user(_get_user_roles(current_user))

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
        "approvals_given": approvals_given,
        "employee_action": employee_action,
        "action_locked_by_date": locked_by_date,
        "custom_current_approver": row.get("custom_current_approver"),
        "can_approve": can_approve,
        "description": row.get("description"),
        "posting_date": str(row.get("posting_date")) if row.get("posting_date") else None,
        "leave_approver": row.get("leave_approver"),
        "leave_approver_name": row.get("leave_approver_name"),
        "docstatus": cint(row.get("docstatus")),
    }


def _leave_query_fields() -> list[str]:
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
    for opt_field in (
        "workflow_state",
        "custom_approver_1",
        "custom_approver_2",
        "custom_approver_3",
        "custom_approver_4",
        "custom_current_approver",
    ):
        if _has_field("Leave Application", opt_field):
            fields.append(opt_field)
    return fields


def _resolve_attendance_request_status(row: dict) -> str:
    wf_state = row.get("workflow_state")
    custom_status = row.get("xcode_approval_status")
    docstatus = cint(row.get("docstatus"))
    if docstatus == 2 or wf_state in {"Cancelled", "Withdrawn"}:
        return "Cancelled"
    if docstatus == 1 or wf_state == "Approved":
        return "Approved"
    if wf_state == "Rejected":
        return "Rejected"
    if wf_state in {"Draft", "Pending Approval"}:
        return "Open"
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
        "workflow_state": row.get("workflow_state"),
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
            return sorted(balances, key=lambda item: str(item.get("leave_type") or ""))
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
    return sorted(results, key=lambda item: str(item.get("leave_type") or ""))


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

    unread_notifications = frappe.db.count(
        "Notification Log",
        {"for_user": user, "read": 0},
    )

    return {
        "today_status": today_status,
        "first_in": first_in,
        "last_out": last_out,
        "last_log_type": last_log_type,
        "today_logs": list(reversed(today_logs)),
        "leave_balances": leave_balances,
        "hr_summary": hr_summary,
        "unread_notifications": unread_notifications,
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

    rows = frappe.get_all(
        "Leave Application",
        filters=filters,
        fields=_leave_query_fields(),
        order_by="creation desc",
        limit_page_length=cint(limit) or 50,
        limit_start=cint(offset) or 0,
    )
    return [_serialize_leave(r, frappe.session.user) for r in rows]


@frappe.whitelist()
def get_my_leave_approvals(limit: int = 50, offset: int = 0):
    """Return Open Leave Applications currently awaiting approval from the signed-in user."""
    user = _require_auth()
    filters: dict[str, object] = {
        "docstatus": 0,
        "status": "Open",
    }
    if _has_field("Leave Application", "custom_current_approver"):
        filters["custom_current_approver"] = user
    else:
        filters["leave_approver"] = user

    rows = frappe.get_all(
        "Leave Application",
        filters=filters,
        fields=_leave_query_fields(),
        order_by="creation desc",
        limit_page_length=cint(limit) or 50,
        limit_start=cint(offset) or 0,
    )
    return [_serialize_leave(r, user) for r in rows]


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
def delete_leave_application(name: str):
    """Allow an employee to delete their own unapproved Leave Application (0 approvals given, docstatus=0)."""
    emp = _require_employee()
    doc = frappe.get_doc("Leave Application", name)

    if doc.employee != emp["name"]:
        frappe.throw(_("You can only delete your own leave applications."), frappe.PermissionError)

    if doc.docstatus != 0:
        frappe.throw(_("Approved or submitted leave applications cannot be deleted. Cancel instead."))

    approvals_given = _compute_approvals_given(doc.as_dict())
    if approvals_given >= 1:
        frappe.throw(_("This request already has an approval and cannot be deleted. Please withdraw it instead."))

    frappe.delete_doc("Leave Application", name)
    frappe.db.commit()
    return {"name": name, "deleted": True}


@frappe.whitelist()
def withdraw_leave_application(name: str):
    """Withdraw a partially-approved Leave Application (>= 1 approval, docstatus=0, >1 day before start)."""
    emp = _require_employee()
    doc = frappe.get_doc("Leave Application", name)

    if doc.employee != emp["name"]:
        frappe.throw(_("You can only withdraw your own leave applications."), frappe.PermissionError)

    if doc.docstatus != 0:
        frappe.throw(_("Only pending leave applications can be withdrawn."))

    if _is_within_one_day_of_start(doc.from_date):
        frappe.throw(_("You can withdraw a leave only up to one full day before it starts. Please contact HR."))

    # Prefer the site's whitelisted withdraw_leave Server Script if present
    if frappe.db.exists("Server Script", {"script_type": "API", "api_method": "withdraw_leave", "disabled": 0}):
        frappe.call("withdraw_leave", name=name)
        frappe.db.commit()
        return {"name": name, "status": "Cancelled", "workflow_state": "Withdrawn"}

    wf_field, wf_states = _get_active_workflow_states("Leave Application")
    doc.db_set("status", "Cancelled", update_modified=True)
    if wf_field and _has_field("Leave Application", wf_field):
        target_wf_state = next((s for s in ("Withdrawn", "Cancelled") if s in wf_states), None)
        if target_wf_state:
            doc.db_set(wf_field, target_wf_state, update_modified=True)
    if _has_field("Leave Application", "custom_current_approver"):
        doc.db_set("custom_current_approver", None, update_modified=True)

    frappe.db.commit()
    return {"name": doc.name, "status": "Cancelled", "workflow_state": "Withdrawn"}


@frappe.whitelist()
def cancel_leave_application(name: str):
    """Cancel an Approved (docstatus=1) Leave Application via native cancel (runs Before/After Cancel guards)."""
    emp = _require_employee()
    doc = frappe.get_doc("Leave Application", name)

    if doc.employee != emp["name"]:
        frappe.throw(_("You can only cancel your own leave applications."), frappe.PermissionError)

    if doc.docstatus != 1:
        frappe.throw(_("Only Approved leave applications can be cancelled. Delete or withdraw pending requests instead."))

    if _is_within_one_day_of_start(doc.from_date):
        frappe.throw(_("You can cancel a leave only up to one full day before it starts. Please contact HR."))

    doc.cancel()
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
    if _has_field("Attendance Request", "workflow_state"):
        fields.append("workflow_state")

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
    """Create a new Attendance Request and submit into Workflow if active."""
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

    # If an active Workflow exists on Attendance Request with "Submit for Approval",
    # automatically move it out of Draft into Pending Approval.
    wf_field, _wf_states = _get_active_workflow_states("Attendance Request")
    if wf_field:
        try:
            from frappe.model.workflow import apply_workflow

            apply_workflow(doc, "Submit for Approval")
            doc.reload()
        except Exception:
            pass

    _notify_hr_users(
        subject=f"New Attendance Request {doc.name} from {emp['employee_name']} ({reason}: {from_date} to {to_date})",
        document_type="Attendance Request",
        document_name=doc.name,
        exclude_user=frappe.session.user,
    )

    frappe.db.commit()
    return _serialize_attendance_request(doc.as_dict())


@frappe.whitelist()
def submit_attendance_request(name: str):
    """Submit a Draft Attendance Request into the active Workflow approval queue."""
    emp = _require_employee()
    doc = frappe.get_doc("Attendance Request", name)

    if doc.employee != emp["name"]:
        frappe.throw(_("You can only submit your own attendance requests."), frappe.PermissionError)

    wf_field, _wf_states = _get_active_workflow_states("Attendance Request")
    if wf_field and _has_field("Attendance Request", wf_field):
        from frappe.model.workflow import apply_workflow

        apply_workflow(doc, "Submit for Approval")
        doc.reload()
        _notify_hr_users(
            subject=f"Attendance Request {doc.name} from {emp['employee_name']} awaits approval ({doc.reason})",
            document_type="Attendance Request",
            document_name=doc.name,
            exclude_user=frappe.session.user,
        )
        frappe.db.commit()

    return _serialize_attendance_request(doc.as_dict())


@frappe.whitelist()
def cancel_attendance_request(name: str):
    """
    Allow an employee to delete a Draft Attendance Request or withdraw a Pending Approval one.
    """
    emp = _require_employee()
    doc = frappe.get_doc("Attendance Request", name)

    if doc.employee != emp["name"]:
        frappe.throw(_("You can only remove your own attendance requests."), frappe.PermissionError)

    wf_field, wf_states = _get_active_workflow_states("Attendance Request")
    wf_state = getattr(doc, wf_field, None) if wf_field and _has_field("Attendance Request", wf_field) else None

    if doc.docstatus == 0:
        if wf_state == "Pending Approval":
            try:
                from frappe.model.workflow import apply_workflow

                apply_workflow(doc, "Withdraw")
                doc.reload()
            except Exception:
                if wf_field and "Withdrawn" in wf_states:
                    doc.db_set(wf_field, "Withdrawn", update_modified=True)
                if _has_field("Attendance Request", "xcode_approval_status"):
                    doc.db_set("xcode_approval_status", "Cancelled", update_modified=True)
            _notify_hr_users(
                subject=f"Attendance Request {doc.name} from {emp['employee_name']} has been withdrawn",
                document_type="Attendance Request",
                document_name=doc.name,
                exclude_user=frappe.session.user,
            )
            frappe.db.commit()
            return {"name": doc.name, "status": "Cancelled", "workflow_state": "Withdrawn"}

        frappe.delete_doc("Attendance Request", name)
        frappe.db.commit()
        return {"name": name, "status": "Deleted", "deleted": True}

    if doc.docstatus == 1:
        doc.cancel()
        frappe.db.commit()
        return {"name": doc.name, "status": "Cancelled"}

    frappe.throw(_("This attendance request is already cancelled."))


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

    filters: dict[str, object] = {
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
def get_hr_employee_checkins(
    from_date: str | None = None,
    to_date: str | None = None,
    log_type: str | None = None,
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
):
    """Read-only HR view of Employee Checkin logs with date range, log type, and employee search."""
    _require_hr()
    start = str(getdate(from_date)) if from_date else nowdate()
    end = str(getdate(to_date)) if to_date else nowdate()

    filters: dict[str, object] = {
        "time": ["between", [f"{start} 00:00:00", f"{end} 23:59:59"]],
    }
    if log_type and log_type.upper() in {"IN", "OUT"}:
        filters["log_type"] = log_type.upper()

    or_filters = None
    if search and search.strip():
        q = f"%{search.strip()}%"
        or_filters = [
            ["employee_name", "like", q],
            ["employee", "like", q],
        ]

    fields = ["name", "employee", "employee_name", "log_type", "time", "device_id"]
    if _has_field("Employee Checkin", "latitude"):
        fields.append("latitude")
    if _has_field("Employee Checkin", "longitude"):
        fields.append("longitude")

    rows = frappe.get_all(
        "Employee Checkin",
        filters=filters,
        or_filters=or_filters,
        fields=fields,
        order_by="time desc",
        limit_page_length=cint(limit) or 100,
        limit_start=cint(offset) or 0,
    )

    # Enrich with department from Employee in a single batched query
    emp_ids = list({r.employee for r in rows if r.employee})
    dept_map = {}
    if emp_ids:
        for e in frappe.get_all(
            "Employee",
            filters={"name": ["in", emp_ids]},
            fields=["name", "department"],
        ):
            dept_map[e.name] = e.department

    in_count = 0
    out_count = 0
    records = []
    for r in rows:
        lt = (r.log_type or "").upper()
        if lt == "IN":
            in_count += 1
        elif lt == "OUT":
            out_count += 1
        records.append(
            {
                "name": r.name,
                "employee": r.employee,
                "employee_name": r.employee_name,
                "department": dept_map.get(r.employee),
                "log_type": r.log_type,
                "time": str(r.time) if r.time else None,
                "latitude": r.get("latitude"),
                "longitude": r.get("longitude"),
                "device_id": r.device_id,
            }
        )

    return {
        "summary": {
            "total": len(records),
            "in_count": in_count,
            "out_count": out_count,
        },
        "records": records,
    }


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

    rows = frappe.get_all(
        "Leave Application",
        filters=filters,
        or_filters=or_filters,
        fields=_leave_query_fields(),
        order_by="creation desc",
        limit_page_length=cint(limit) or 100,
        limit_start=cint(offset) or 0,
    )
    return [_serialize_leave(r, frappe.session.user) for r in rows]


@frappe.whitelist()
def action_leave_application(name: str, action: str, note: str | None = None):
    """
    Approve, Reject, or Return a Leave Application.
    When an active Workflow exists (e.g. multi-level Leave Application Approval),
    drives frappe.model.workflow.apply_workflow directly so role-gating,
    custom_current_approver scoping, and empty-slot auto-skipping are preserved.
    """
    user = _require_auth()
    roles = _get_user_roles(user)
    if not (_is_hr_user(roles) or "Leave Approver" in roles or user == "Administrator"):
        frappe.throw(_("Access restricted to HR or Leave Approvers."), frappe.PermissionError)

    action = (action or "").lower().strip()
    if action not in {"approve", "reject", "return"}:
        frappe.throw(_("Invalid action. Must be approve, reject, or return."))

    doc = frappe.get_doc("Leave Application", name)
    if doc.docstatus != 0 or doc.status != "Open":
        frappe.throw(_("This leave application is no longer Open."))

    wf_field, _wf_states = _get_active_workflow_states("Leave Application")
    if wf_field and _has_field("Leave Application", wf_field):
        # Enforce §3 guards: must hold Leave Approver and be custom_current_approver
        if user != "Administrator":
            if "Leave Approver" not in roles:
                frappe.throw(_("You need the Leave Approver role to act on this workflow."), frappe.PermissionError)
            cur_approver = doc.get("custom_current_approver") if _has_field("Leave Application", "custom_current_approver") else None
            if cur_approver and cur_approver != user:
                frappe.throw(_("This request is currently awaiting approval from another approver."), frappe.PermissionError)

        wf_action_map = {
            "approve": "Approve",
            "reject": "Reject",
            "return": "Return for Modification",
        }
        wf_action = wf_action_map[action]

        if note and _has_field("Leave Application", "custom_approval_remarks"):
            doc.custom_approval_remarks = note
            doc.db_set("custom_approval_remarks", note, update_modified=False)
        elif action in {"reject", "return"} and _has_field("Leave Application", "custom_approval_remarks"):
            frappe.throw(_("Please enter a reason before returning or rejecting."))

        if note and _has_field("Leave Application", "xcode_reviewer_note"):
            doc.xcode_reviewer_note = note
            doc.db_set("xcode_reviewer_note", note, update_modified=False)

        from frappe.model.workflow import apply_workflow

        apply_workflow(doc, wf_action)
        doc.reload()

        if note:
            doc.add_comment("Comment", text=f"{wf_action}: {note}")

        frappe.db.commit()
        return _serialize_leave(doc.as_dict(), user)

    # Non-workflow fallback (standard HRMS site)
    _require_hr()
    target_status = "Approved" if action == "approve" else "Rejected"
    doc.status = target_status
    if note and _has_field("Leave Application", "xcode_reviewer_note"):
        doc.xcode_reviewer_note = note

    doc.flags.ignore_permissions = True
    doc.save()
    if doc.docstatus == 0:
        doc.submit()

    if note:
        doc.add_comment("Comment", text=f"HR {doc.status}: {note}")

    frappe.db.commit()
    return _serialize_leave(doc.as_dict(), user)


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
    if _has_field("Attendance Request", "workflow_state"):
        fields.append("workflow_state")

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
    """Approve or reject an Open Attendance Request as HR (Workflow-aware)."""
    _require_hr()
    action = (action or "").lower().strip()
    if action not in {"approve", "reject"}:
        frappe.throw(_("Invalid action. Must be approve or reject."))

    doc = frappe.get_doc("Attendance Request", name)
    current_status = _resolve_attendance_request_status(doc.as_dict())
    if current_status != "Open":
        frappe.throw(_("This attendance request is no longer Open."))

    if note and _has_field("Attendance Request", "xcode_reviewer_note"):
        doc.xcode_reviewer_note = note
        doc.db_set("xcode_reviewer_note", note, update_modified=False)

    wf_field, _wf_states = _get_active_workflow_states("Attendance Request")
    emp_user = frappe.db.get_value("Employee", doc.employee, "user_id") if doc.employee else None

    if wf_field and _has_field("Attendance Request", wf_field):
        from frappe.model.workflow import apply_workflow

        wf_action = "Approve" if action == "approve" else "Reject"
        apply_workflow(doc, wf_action)
        doc.reload()
        if note:
            doc.add_comment("Comment", text=f"HR {wf_action}: {note}")
        if emp_user:
            verb = "approved" if action == "approve" else "rejected"
            _notify_users(
                [emp_user],
                subject=f"Your Attendance Request {doc.name} has been {verb}",
                document_type="Attendance Request",
                document_name=doc.name,
                exclude_user=frappe.session.user,
            )
        frappe.db.commit()
        return _serialize_attendance_request(doc.as_dict())

    doc.flags.ignore_permissions = True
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


# ---------------------------------------------------------------------------
# G. Notifications (Notification Log)
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_my_notifications(limit: int = 50, offset: int = 0):
    """Return local Frappe Notification Log alerts for the logged-in user."""
    user = _require_auth()
    unread_count = frappe.db.count("Notification Log", {"for_user": user, "read": 0})
    rows = frappe.get_all(
        "Notification Log",
        filters={"for_user": user},
        fields=[
            "name",
            "subject",
            "document_type",
            "document_name",
            "from_user",
            "read",
            "creation",
        ],
        order_by="creation desc",
        limit_page_length=cint(limit) or 50,
        limit_start=cint(offset) or 0,
    )
    records = [
        {
            "name": r.name,
            "subject": r.subject or "",
            "document_type": r.document_type,
            "document_name": r.document_name,
            "from_user": r.from_user,
            "read": cint(r.read),
            "creation": str(r.creation) if r.creation else None,
        }
        for r in rows
    ]
    return {"unread_count": unread_count, "records": records}


@frappe.whitelist()
def mark_notification_read(name: str):
    """Mark a single Notification Log item as read for the logged-in user."""
    user = _require_auth()
    doc = frappe.get_doc("Notification Log", name)
    if doc.for_user != user:
        frappe.throw(_("You can only update your own notifications."), frappe.PermissionError)
    if not cint(doc.read):
        doc.db_set("read", 1, update_modified=False)
        frappe.db.commit()
    return {"name": doc.name, "read": 1}


@frappe.whitelist()
def get_notification_document(document_type: str, document_name: str):
    """Fetch full serialized details for a Leave Application or Attendance Request linked to a notification."""
    user = _require_auth()
    roles = _get_user_roles(user)
    is_hr = _is_hr_user(roles) or user == "Administrator"
    emp = _get_linked_employee(user)

    if document_type == "Leave Application":
        if not frappe.db.exists("Leave Application", document_name):
            frappe.throw(_("Leave Application not found."), frappe.DoesNotExistError)
        doc = frappe.get_doc("Leave Application", document_name)
        row = doc.as_dict()
        approvers = {
            row.get(f)
            for f in (
                "leave_approver",
                "custom_approver_1",
                "custom_approver_2",
                "custom_approver_3",
                "custom_approver_4",
                "custom_current_approver",
            )
            if row.get(f)
        }
        is_owner = bool(emp and doc.employee == emp["name"]) or doc.owner == user
        if not (is_hr or is_owner or user in approvers):
            frappe.throw(_("You do not have permission to view this leave application."), frappe.PermissionError)
        return {
            "document_type": "Leave Application",
            "document": _serialize_leave(row, user),
        }

    if document_type == "Attendance Request":
        if not frappe.db.exists("Attendance Request", document_name):
            frappe.throw(_("Attendance Request not found."), frappe.DoesNotExistError)
        doc = frappe.get_doc("Attendance Request", document_name)
        is_owner = bool(emp and doc.employee == emp["name"]) or doc.owner == user
        if not (is_hr or is_owner):
            frappe.throw(_("You do not have permission to view this attendance request."), frappe.PermissionError)
        serialized = _serialize_attendance_request(doc.as_dict())
        serialized["can_approve"] = is_hr and serialized["status"] == "Open" and cint(doc.docstatus) == 0
        return {
            "document_type": "Attendance Request",
            "document": serialized,
        }

    if document_type == "Expense Claim":
        if not frappe.db.exists("Expense Claim", document_name):
            frappe.throw(_("Expense Claim not found."), frappe.DoesNotExistError)
        doc = frappe.get_doc("Expense Claim", document_name)
        is_owner = bool(emp and doc.employee == emp["name"]) or doc.owner == user
        is_approver = _can_approve_expense_claim(doc, user, roles)
        if not (is_hr or is_owner or is_approver):
            frappe.throw(_("You do not have permission to view this expense claim."), frappe.PermissionError)
        return {
            "document_type": "Expense Claim",
            "document": _serialize_expense_claim(doc, user, roles),
        }

    frappe.throw(_("Unsupported notification document type."))


# ---------------------------------------------------------------------------
# H. Expense Claims (Employee Self-Service & HR / Expense Approver)
# ---------------------------------------------------------------------------


def _can_approve_expense_claim(doc, user: str, roles: list[str]) -> bool:
    if cint(doc.docstatus) != 0:
        return False
    if (doc.approval_status or "Draft") != "Draft":
        return False
    if user == "Administrator" or _is_hr_user(roles):
        return True
    if "Expense Approver" in roles:
        if not doc.expense_approver or doc.expense_approver == user:
            return True
    return False


def _serialize_expense_claim(doc, current_user: str | None = None, roles: list[str] | None = None) -> dict:
    currency = (
        frappe.db.get_value("Company", doc.company, "default_currency")
        if getattr(doc, "company", None)
        else None
    ) or "AED"

    items = []
    for row in getattr(doc, "expenses", None) or []:
        items.append(
            {
                "name": row.name,
                "expense_date": str(row.expense_date) if row.expense_date else None,
                "expense_type": row.expense_type,
                "amount": flt(row.amount),
                "sanctioned_amount": flt(row.sanctioned_amount),
                "description": row.description or "",
            }
        )

    can_approve = False
    if current_user:
        user_roles = roles if roles is not None else _get_user_roles(current_user)
        can_approve = _can_approve_expense_claim(doc, current_user, user_roles)

    display_status = doc.status or doc.approval_status or "Draft"
    if cint(doc.docstatus) == 2:
        display_status = "Cancelled"
    elif doc.approval_status == "Rejected":
        display_status = "Rejected"
    elif cint(doc.docstatus) == 1 and display_status in {"Unpaid", "Submitted", ""}:
        display_status = "Approved"

    attachments = frappe.get_all(
        "File",
        filters={
            "attached_to_doctype": "Expense Claim",
            "attached_to_name": doc.name,
        },
        fields=["name", "file_name", "file_url"],
        order_by="creation asc",
    )

    return {
        "name": doc.name,
        "employee": doc.employee,
        "employee_name": doc.employee_name,
        "department": doc.department,
        "company": doc.company,
        "posting_date": str(doc.posting_date) if doc.posting_date else None,
        "total_claimed_amount": flt(doc.total_claimed_amount),
        "total_sanctioned_amount": flt(doc.total_sanctioned_amount),
        "approval_status": doc.approval_status or "Draft",
        "status": display_status,
        "currency": currency,
        "remark": doc.remark or "",
        "expense_approver": doc.expense_approver,
        "docstatus": cint(doc.docstatus),
        "can_approve": can_approve,
        "expenses": items,
        "attachments": [
            {
                "name": f.name,
                "file_name": f.file_name,
                "file_url": f.file_url,
            }
            for f in attachments
        ],
    }


@frappe.whitelist()
def get_expense_claim_types():
    """Return all configured Expense Claim Types and the employee's company currency."""
    user = _require_auth()
    emp = _get_linked_employee(user)
    currency = "AED"
    if emp and emp.get("company"):
        currency = frappe.db.get_value("Company", emp["company"], "default_currency") or "AED"

    rows = frappe.get_all(
        "Expense Claim Type",
        fields=["name", "description"],
        order_by="name asc",
        limit_page_length=100,
    )
    return {
        "currency": currency,
        "types": [{"name": r.name, "description": r.description or ""} for r in rows],
    }


@frappe.whitelist()
def get_my_expense_claims(status: str | None = None, limit: int = 50, offset: int = 0):
    """Return Expense Claims for the logged-in employee."""
    emp = _require_employee()
    user = frappe.session.user
    roles = _get_user_roles(user)

    names = frappe.get_all(
        "Expense Claim",
        filters={"employee": emp["name"]},
        pluck="name",
        order_by="creation desc",
        limit_page_length=cint(limit) or 50,
        limit_start=cint(offset) or 0,
    )

    results = []
    for name in names:
        doc = frappe.get_doc("Expense Claim", name)
        item = _serialize_expense_claim(doc, user, roles)
        if status and status != "All" and item["status"] != status:
            continue
        results.append(item)
    return results


@frappe.whitelist()
def create_expense_claim(
    expenses=None,
    posting_date: str | None = None,
    remark: str | None = None,
    attachments=None,
):
    """Create a new Draft Expense Claim for the logged-in employee and notify HR / Expense Approver."""
    emp = _require_employee()
    user = frappe.session.user
    roles = _get_user_roles(user)

    if isinstance(expenses, str):
        expenses = frappe.parse_json(expenses)

    if not isinstance(expenses, list) or len(expenses) == 0:
        frappe.throw(_("Please add at least one expense item."))
        raise frappe.ValidationError

    child_rows = []
    for row in expenses:
        expense_type = (row.get("expense_type") or "").strip()
        amount = flt(row.get("amount"))
        if not expense_type:
            frappe.throw(_("Expense Type is required for every item."))
        if amount <= 0:
            frappe.throw(_("Amount must be greater than 0."))
        child_rows.append(
            {
                "expense_date": getdate(row.get("expense_date") or nowdate()),
                "expense_type": expense_type,
                "amount": amount,
                "sanctioned_amount": amount,
                "description": (row.get("description") or "").strip(),
            }
        )

    expense_approver = frappe.db.get_value("Employee", emp["name"], "expense_approver")
    payable_account = frappe.db.get_value("Company", emp["company"], "default_expense_claim_payable_account")

    doc_data: dict[str, object] = {
        "doctype": "Expense Claim",
        "employee": emp["name"],
        "company": emp["company"],
        "posting_date": getdate(posting_date or nowdate()),
        "approval_status": "Draft",
        "remark": (remark or "").strip(),
        "expenses": child_rows,
    }
    if expense_approver:
        doc_data["expense_approver"] = expense_approver
    if payable_account:
        doc_data["payable_account"] = payable_account

    doc = frappe.get_doc(doc_data)
    doc.insert(ignore_permissions=True)

    # Save optional base64 receipt attachments onto the Expense Claim
    if isinstance(attachments, str):
        attachments = frappe.parse_json(attachments)
    if isinstance(attachments, list):
        for idx, att in enumerate(attachments):
            if not isinstance(att, dict):
                continue
            b64_data = att.get("content_base64") or ""
            if not b64_data:
                continue
            if "," in b64_data:
                b64_data = b64_data.split(",", 1)[1]
            filename = (att.get("filename") or f"receipt_{idx + 1}.jpg").strip()
            try:
                file_bytes = base64.b64decode(b64_data)
                frappe.get_doc(
                    {
                        "doctype": "File",
                        "file_name": filename,
                        "attached_to_doctype": "Expense Claim",
                        "attached_to_name": doc.name,
                        "content": file_bytes,
                        "is_private": 1,
                    }
                ).insert(ignore_permissions=True)
            except Exception:
                pass

    # Notify expense approver + HR users
    subject = f"New Expense Claim {doc.name} from {emp['employee_name']} ({flt(doc.total_claimed_amount):.2f})"
    if expense_approver:
        _notify_users(
            [expense_approver],
            subject=subject,
            document_type="Expense Claim",
            document_name=doc.name,
            exclude_user=user,
        )
    _notify_hr_users(
        subject=subject,
        document_type="Expense Claim",
        document_name=doc.name,
        exclude_user=user,
    )

    frappe.db.commit()
    return _serialize_expense_claim(doc, user, roles)


@frappe.whitelist()
def delete_expense_claim(name: str):
    """Allow an employee to delete their own Draft (unapproved) Expense Claim."""
    emp = _require_employee()
    doc = frappe.get_doc("Expense Claim", name)

    if doc.employee != emp["name"]:
        frappe.throw(_("You can only delete your own expense claims."), frappe.PermissionError)

    if cint(doc.docstatus) != 0 or (doc.approval_status or "Draft") != "Draft":
        frappe.throw(_("Only Draft expense claims can be deleted."))

    frappe.delete_doc("Expense Claim", name, ignore_permissions=True)
    frappe.db.commit()
    return {"name": name, "deleted": True}


@frappe.whitelist()
def get_hr_expense_claims(
    status: str | None = None,
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
):
    """HR / Expense Approver view of employee Expense Claims."""
    user = _require_auth()
    roles = _get_user_roles(user)
    if not (_is_hr_user(roles) or "Expense Approver" in roles or user == "Administrator"):
        frappe.throw(_("Access restricted to HR or Expense Approvers."), frappe.PermissionError)

    filters: dict[str, object] = {}
    if not (_is_hr_user(roles) or user == "Administrator"):
        filters["expense_approver"] = user

    or_filters = None
    if search and search.strip():
        q = f"%{search.strip()}%"
        or_filters = [
            ["employee_name", "like", q],
            ["employee", "like", q],
            ["department", "like", q],
        ]

    names = frappe.get_all(
        "Expense Claim",
        filters=filters,
        or_filters=or_filters,
        pluck="name",
        order_by="creation desc",
        limit_page_length=cint(limit) or 100,
        limit_start=cint(offset) or 0,
    )

    results = []
    for name in names:
        doc = frappe.get_doc("Expense Claim", name)
        item = _serialize_expense_claim(doc, user, roles)
        if status and status != "All":
            if status == "Open" and item["status"] != "Draft":
                continue
            elif status != "Open" and item["status"] != status:
                continue
        results.append(item)
    return results


@frappe.whitelist()
def action_expense_claim(name: str, action: str, note: str | None = None):
    """Approve or Reject a Draft Expense Claim as HR / Expense Approver."""
    user = _require_auth()
    roles = _get_user_roles(user)
    doc = frappe.get_doc("Expense Claim", name)

    if not _can_approve_expense_claim(doc, user, roles):
        frappe.throw(_("You do not have permission to act on this expense claim."), frappe.PermissionError)

    action = (action or "").lower().strip()
    if action not in {"approve", "reject"}:
        frappe.throw(_("Invalid action. Must be approve or reject."))

    doc.flags.ignore_permissions = True
    if action == "approve":
        doc.approval_status = "Approved"
        for row in doc.expenses or []:
            if not flt(row.sanctioned_amount):
                row.sanctioned_amount = flt(row.amount)
    else:
        doc.approval_status = "Rejected"

    if note:
        existing_remark = (doc.remark or "").strip()
        label = "Approved" if action == "approve" else "Rejected"
        doc.remark = f"{existing_remark}\n{label}: {note}".strip() if existing_remark else f"{label}: {note}"

    doc.save()
    if cint(doc.docstatus) == 0:
        doc.submit()

    if note:
        doc.add_comment("Comment", text=f"HR {doc.approval_status}: {note}")

    emp_user = frappe.db.get_value("Employee", doc.employee, "user_id") if doc.employee else None
    if emp_user:
        verb = "approved" if action == "approve" else "rejected"
        _notify_users(
            [emp_user],
            subject=f"Your Expense Claim {doc.name} has been {verb}",
            document_type="Expense Claim",
            document_name=doc.name,
            exclude_user=user,
        )

    frappe.db.commit()
    return _serialize_expense_claim(doc, user, roles)
