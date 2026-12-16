app_name = "thinknxg_deploy"
app_title = "thinkNXG"
app_publisher = "thinkNXG Technologies"
app_description = "thinkNXG & thinkNXG ERP Deployment Manager"
app_email = "sales@kreatao.com"
app_license = "mit"

# Apps
# ------------------

# required_apps = []

# Each item in the list will be shown as an app in the apps page
add_to_apps_screen = [
	{
		"name": "thinknxg_deploy",
		"logo": "/assets/thinknxg_deploy/images/icon.png",
		"title": "thinkNXG",
		"route": "app/thinknxg",
		"has_permission": "thinknxg_deploy.has_app_permission",
	}
]


doc_events = {"User": {"after_insert": "thinknxg_deploy.add_user_role"}}

fixtures = [
	{"dt": "Role", "filters": {"name": ("in", ("thinkNXG Deploy User",))}},
	{
		"dt": "Custom DocPerm",
		"filters": {"parent": ("in", ("thinkNXG Site", "Server", "Apps", "Custom Image", "Ansible Log"))},
	},
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/thinknxg_deploy/css/thinknxg_deploy.css"
# app_include_js = "/assets/thinknxg_deploy/js/thinknxg_deploy.js"

# include js, css files in header of web template
# web_include_css = "/assets/thinknxg_deploy/css/thinknxg_deploy.css"
# web_include_js = "/assets/thinknxg_deploy/js/thinknxg_deploy.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "thinknxg_deploy/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "thinknxg_deploy/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
home_page = "dashboard"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {"methods": "thinknxg_deploy.api.get_public_ssh_key"}

# Installation
# ------------

# before_install = "thinknxg_deploy.install.before_install"
after_install = "thinknxg_deploy.install.after_install"
after_migrate = "thinknxg_deploy.install.after_migrate"

# Uninstallation
# ------------

# before_uninstall = "thinknxg_deploy.uninstall.before_uninstall"
# after_uninstall = "thinknxg_deploy.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "thinknxg_deploy.utils.before_app_install"
# after_app_install = "thinknxg_deploy.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "thinknxg_deploy.utils.before_app_uninstall"
# after_app_uninstall = "thinknxg_deploy.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "thinknxg_deploy.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

# Scheduled Tasks
# ---------------

scheduler_events = {
	"cron": {
		"*/5 * * * *": [
			"thinknxg_deploy.utils.ansible_runner.ping_all_servers",
			# Deployments whose worker or server stopped are marked Interrupted so they can be resumed.
			"thinknxg_deploy.thinknxg_deploy.doctype.deployment_run.deployment_run.mark_stale_runs_job",
		],
		# Starts due backups, retries failed ones, marks stuck runs as interrupted.
		"*/15 * * * *": [
			"thinknxg_deploy.backup.service.tick",
		],
	},
	"daily": [
		"thinknxg_deploy.backup.service.abort_stale_uploads",
		"thinknxg_deploy.backup.service.prune_legacy_all",
	],
	"daily_long": [
		"thinknxg_deploy.thinknxg_deploy.utils.catalog_sync.sync_due_sources",
	],
}


# Testing
# -------

# before_tests = "thinknxg_deploy.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "thinknxg_deploy.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "thinknxg_deploy.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

ignore_links_on_delete = ["Ansible Log"]

# Request Events
# ----------------
# before_request = ["thinknxg_deploy.utils.before_request"]
# after_request = ["thinknxg_deploy.utils.after_request"]

# Job Events
# ----------
# before_job = ["thinknxg_deploy.utils.before_job"]
# after_job = ["thinknxg_deploy.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"thinknxg_deploy.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

default_log_clearing_doctypes = {
	"Ansible Log": 30  # days to retain logs
}

# Backups: a user sees a site's backups only if they can see the site.
permission_query_conditions = {
	"Site Backup": "thinknxg_deploy.backup.permissions.site_backup_conditions",
	"Restore Run": "thinknxg_deploy.backup.permissions.restore_run_conditions",
}

has_permission = {
	"Site Backup": "thinknxg_deploy.backup.permissions.site_backup_has_permission",
}
