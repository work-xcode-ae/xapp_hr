# XERP HR (`xerp_hr`)

Dedicated Frappe / HRMS companion backend for the **xerp_hr** mobile application.

## Features & Customizations Included
- **Compatibility Gate** (`xerp_hr.api.check_app_status`) verified before login.
- **Token-Based Login & Role Gate** (`xerp_hr.api.login`, `get_user_context`, `logout`) restricting access to active Employees and HR users (`HR Manager` / `HR User`).
- **Home Dashboard Summary** (`get_dashboard_summary`) for today's check-in state, leave balances, and HR pending approval counts.
- **Employee Self-Service APIs**: Check-In/Out with optional GPS, Attendance history, Leave balances & applications, Attendance Requests.
- **HR Management & Approvals APIs**: Team Attendance with summary counts & filters, Team Leaves, Leave & Attendance Request Approve/Reject with optional reviewer notes.
- **Automatic Idempotent Setup (`after_install` & `after_migrate`)**:
  - Adds `xcode_approval_status` and `xcode_reviewer_note` custom fields on `Attendance Request`.
  - Adds `xcode_reviewer_note` custom field on `Leave Application`.
  - Adds `latitude` and `longitude` custom fields on `Employee Checkin` only if not already present in the installed HRMS version.
  - Extends `Attendance Request.reason` Select options with `Work From Home`, `On Duty`, `Missing Check-In`, `Missing Check-Out`, and `Field Visit` while preserving existing site options.

## Installation on Your Frappe Bench

1. Copy or clone `frappe_app/xerp_hr` into your bench's `apps/` directory (or install from your Git repo with `bench get-app`):

```bash
# If installing from a local folder:
cp -r /Users/apple/xcode_erp_projects/xcode_hr_app/frappe_app/xerp_hr ~/frappe-bench/apps/xerp_hr
cd ~/frappe-bench
./env/bin/pip install -e apps/xerp_hr

# Register in apps.txt if not already listed
grep -qxF 'xerp_hr' sites/apps.txt || echo 'xerp_hr' >> sites/apps.txt

# Install on your site and run migrations
bench --site your-site.example.com install-app xerp_hr
bench --site your-site.example.com migrate
bench restart
```

2. Verify the compatibility endpoint:

```bash
curl https://your-site.example.com/api/method/xerp_hr.api.check_app_status
```

You should receive:
```json
{
  "message": {
    "installed": true,
    "app_name": "xerp_hr",
    "app_version": "1.0.0",
    "min_mobile_version": "1.0.0",
    "features": {
      "gps_checkin": true,
      "attendance_requests": true,
      "hr_approvals": true
    }
  }
}
```
