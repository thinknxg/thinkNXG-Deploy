import frappe

from thinknxg_deploy.thinknxg_deploy.utils.web import require_login, ui_context


def get_context(context):
	require_login("/settings")
	context.no_cache = 1
	ui_context(context, "settings", "Settings")
	context.roles = [r for r in frappe.get_roles() if r not in ("All", "Guest", "Desk User")]
	return context
