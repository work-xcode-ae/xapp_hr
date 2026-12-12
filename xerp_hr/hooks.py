app_name = "xerp_hr"
app_title = "XERP HR"
app_publisher = "Xcode"
app_description = "Dedicated backend API and customizations for the xerp_hr mobile application"
app_email = "dev@xcode.ae"
app_license = "MIT"

required_apps = ["frappe", "hrms"]

after_install = "xerp_hr.setup.after_install"
after_migrate = "xerp_hr.setup.after_migrate"
