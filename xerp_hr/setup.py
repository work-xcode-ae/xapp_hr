import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

DEFAULT_ATTENDANCE_REASONS = [
    "Work From Home",
    "On Duty",
    "Missing Check-In",
    "Missing Check-Out",
    "Field Visit",
]


def after_install():
    setup_customizations()


def after_migrate():
    setup_customizations()


def setup_customizations():
    """Idempotently create custom fields and property setters needed by xerp_hr."""
    _ensure_custom_fields()
    _ensure_attendance_request_reasons()
    frappe.clear_cache()


def _ensure_custom_fields():
    custom_fields = {}

    if frappe.db.exists("DocType", "Attendance Request"):
        custom_fields["Attendance Request"] = [
            {
                "fieldname": "xcode_approval_status",
                "label": "Approval Status",
                "fieldtype": "Select",
                "options": "Open\nApproved\nRejected\nCancelled",
                "default": "Open",
                "insert_after": "explanation",
                "in_list_view": 1,
                "allow_on_submit": 1,
            },
            {
                "fieldname": "xcode_reviewer_note",
                "label": "HR Reviewer Note",
                "fieldtype": "Small Text",
                "insert_after": "xcode_approval_status",
                "allow_on_submit": 1,
            },
        ]

    if frappe.db.exists("DocType", "Leave Application"):
        custom_fields["Leave Application"] = [
            {
                "fieldname": "xcode_reviewer_note",
                "label": "HR Reviewer Note",
                "fieldtype": "Small Text",
                "insert_after": "description",
                "allow_on_submit": 1,
            },
        ]

    # Add GPS fields to Employee Checkin only if not already provided by HRMS version
    if frappe.db.exists("DocType", "Employee Checkin"):
        meta = frappe.get_meta("Employee Checkin")
        checkin_fields = []
        if not meta.has_field("latitude"):
            checkin_fields.append(
                {
                    "fieldname": "latitude",
                    "label": "Latitude",
                    "fieldtype": "Float",
                    "precision": "6",
                    "insert_after": "device_id",
                }
            )
        if not meta.has_field("longitude"):
            checkin_fields.append(
                {
                    "fieldname": "longitude",
                    "label": "Longitude",
                    "fieldtype": "Float",
                    "precision": "6",
                    "insert_after": "latitude",
                }
            )
        if checkin_fields:
            custom_fields["Employee Checkin"] = checkin_fields

    if custom_fields:
        create_custom_fields(custom_fields, update=True)


def _ensure_attendance_request_reasons():
    """Ensure Attendance Request.reason Select includes all mobile app reasons without removing site options."""
    if not frappe.db.exists("DocType", "Attendance Request"):
        return

    meta = frappe.get_meta("Attendance Request")
    reason_field = meta.get_field("reason")
    if not reason_field or reason_field.fieldtype != "Select":
        return

    existing_options = [opt.strip() for opt in (reason_field.options or "").split("\n") if opt.strip()]
    merged = list(existing_options)
    for opt in DEFAULT_ATTENDANCE_REASONS:
        if opt not in merged:
            merged.append(opt)

    if merged != existing_options:
        make_property_setter(
            doctype="Attendance Request",
            fieldname="reason",
            property="options",
            value="\n".join(merged),
            property_type="Text",
            for_doctype=False,
        )
