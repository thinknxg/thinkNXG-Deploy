import frappe

from thinknxg_deploy.thinknxg_deploy.utils import overview
from thinknxg_deploy.thinknxg_deploy.utils.web import require_login, ui_context


def get_context(context):
	name = frappe.form_dict.name or ""
	require_login(f"/server?name={name}")
	context.no_cache = 1
	ui_context(context, "servers", name or "Server", crumbs=[("Servers", "/servers")])
	row = next((s for s in overview.servers() if s.name == name), None)
	if not row:
		frappe.local.response["http_status_code"] = 404
		context.server = None
		context.page_title = "Server not found"
		return context
	context.server = row
	context.page_title = row.server_ip
	context.sites = [s for s in overview.sites() if s.server_name == name]
	context.logs = frappe.get_all(
		"Ansible Log",
		filters={"server_name": name},
		fields=["name", "operation", "status", "rc", "executed_on", "site_name"],
		order_by="executed_on desc",
		limit_page_length=15,
	)
	context.can_write = frappe.has_permission("Server", "write", doc=name)
	return context
