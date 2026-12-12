import frappe

from thinknxg_deploy.thinknxg_deploy.utils import overview
from thinknxg_deploy.thinknxg_deploy.utils.web import require_login, ui_context


def get_context(context):
	require_login("/deployments")
	context.no_cache = 1
	view = frappe.form_dict.view or "all"
	history = view == "history"
	ui_context(
		context, "history" if history else "deployments", "Deployment History" if history else "Deployments"
	)
	rows = overview.deployments(300)
	context.view = view
	context.deployments = rows
	context.active = [r for r in rows if "run" in r["badge"] or r["status"] in ("Queued", "Draft")]
	context.pipeline = [
		("Queued", "clock"),
		("Preparing", "shield-check"),
		("Building", "package"),
		("Deploying", "rocket"),
		("Successful", "circle-check"),
	]
	return context
