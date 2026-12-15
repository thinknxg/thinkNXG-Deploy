import math

import frappe

from thinknxg_deploy.thinknxg_deploy.utils.overview import server_labels
from thinknxg_deploy.thinknxg_deploy.utils.web import require_login, ui_context

PAGE_LENGTH = 25


def get_context(context):
	require_login("/log")
	context.no_cache = 1
	ui_context(context, "logs", "Activity Logs")

	user = frappe.session.user
	try:
		page = max(1, int(frappe.form_dict.page or 1))
	except ValueError:
		page = 1
	status = frappe.form_dict.status or ""
	filters = {"triggered_by": user}
	if status in ("Success", "Failed", "Unreachable", "Running"):
		filters["status"] = status

	total = frappe.db.count("Ansible Log", filters=filters)
	pages = max(1, math.ceil(total / PAGE_LENGTH))
	page = min(page, pages)
	logs = frappe.get_list(
		"Ansible Log",
		filters=filters,
		fields=[
			"name",
			"operation",
			"server_name",
			"status",
			"rc",
			"executed_on",
			"site_name",
			"bench_name",
			"stdout_tail",
			"stderr_tail",
		],
		order_by="executed_on desc",
		limit_start=(page - 1) * PAGE_LENGTH,
		limit_page_length=PAGE_LENGTH,
	)
	labels = server_labels({log.server_name for log in logs if log.server_name})
	for log in logs:
		log["server_label"] = labels.get(log.server_name, log.server_name)
	context.logs = logs
	context.logs_json = [
		{
			"name": log.name,
			"title": f"{log.operation} · {log.server_label or ''}",
			"status": log.status,
			"when": str(log.executed_on),
			"stdout": log.stdout_tail or "",
			"stderr": log.stderr_tail or "",
		}
		for log in logs
	]
	context.page = page
	context.pages = pages
	context.total = total
	context.status = status
	return context
