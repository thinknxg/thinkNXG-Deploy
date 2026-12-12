import frappe

from thinknxg_deploy.thinknxg_deploy.doctype.server.server import Server
from thinknxg_deploy.thinknxg_deploy.utils import sources
from thinknxg_deploy.thinknxg_deploy.utils.web import require_login, ui_context


def get_context(context):
	require_login("/self-host")
	context.no_cache = 1
	ui_context(context, "servers", "Add New Server", crumbs=[("Servers", "/servers")])
	context.public_key = Server._read_local_public_key()
	context.apps = get_apps()
	context.user_email = frappe.session.user
	context.user_servers = get_user_servers()
	context.frappe_versions = get_frappe_versions()
	return context


def get_user_servers():
	return frappe.get_all(
		"Server",
		filters={"owner": frappe.session.user},
		fields=["name", "server_ip", "ssh_user", "ssh_port", "verify_status"],
		order_by="creation desc",
	)


def get_apps():
	rows = frappe.get_all(
		"Apps",
		filters={"is_public": 1, "enabled": 1, "is_framework": 0},
		fields=["name", "app_name", "branch", "repo_url", "scrubbed_name", "app_category", "app_logo"],
		order_by="app_name asc",
	)
	return sources.sort_by_catalog_order(rows)


def get_frappe_versions():
	return frappe.get_all(
		"App Version",
		filters={"enabled": 1},
		fields=["name", "version", "major", "is_default", "badge_image", "python_version", "node_version"],
		order_by="major desc",
	)
