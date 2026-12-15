import frappe

from thinknxg_deploy.thinknxg_deploy.utils import overview
from thinknxg_deploy.thinknxg_deploy.utils.web import require_login, ui_context


def get_context(context):
	require_login("/dashboard")
	context.no_cache = 1
	ui_context(context, "dashboard", "Dashboard")
	server_rows = overview.servers()
	site_rows = overview.sites()
	deploy_rows = overview.deployments(100)
	context.servers = server_rows
	context.sites = site_rows
	context.deployments = deploy_rows[:50]
	context.busy = any("run" in (r.get("badge") or "") for r in [*site_rows, *deploy_rows])
	context.numbers = overview.dashboard_numbers(server_rows, site_rows, deploy_rows)
	context.activity = overview.activity(10)
	context.greeting = overview.greeting(frappe.utils.now_datetime().hour)
	return context
