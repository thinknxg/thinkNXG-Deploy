"""Real data for the dashboard, server, domain, deployment and health pages.

Nothing here is estimated: every figure is counted from the records the app keeps.
"""

from __future__ import annotations

import frappe

SERVER_STATUS = {
	"Verified": ("Connected", "ok"),
	"Prepared": ("Connected", "ok"),
	"Failed": ("Failed", "bad"),
	"Verifying": ("Pending", "info run"),
	"Preparing": ("Pending", "info run"),
	"Not Verified": ("Unverified", ""),
	"Not Prepared": ("Unverified", ""),
}
SITE_STATUS = {
	"Deployed": "ok",
	"Ready To Deploy": "info",
	"Not Deployed": "",
	"Building": "info run",
	"Deploying": "info run",
	"Build Failed": "bad",
	"Failed": "bad",
	"Stopped": "warn",
}
RUN_STATUS = {
	"Successful": "ok",
	"Success": "ok",
	"Built": "ok",
	"Completed": "ok",
	"Failed": "bad",
	"Unreachable": "bad",
	"Running": "info run",
	"Building": "info run",
	"In Progress": "info run",
	"Queued": "",
	"Draft": "",
	"Pending": "",
	"Rolled Back": "warn",
	"Rolling Back": "warn run",
	"Checking": "info run",
	"Backing Up": "info run",
	"Building Image": "info run",
	"Deploying": "info run",
	"Migrating": "info run",
}


def server_status(status: str | None) -> tuple[str, str]:
	return SERVER_STATUS.get(status or "", (status or "Unverified", ""))


def server_labels(names=None) -> dict[str, str]:
	"""Server ID -> the name the user gave it (the ID when none was set)."""
	filters = {"name": ["in", list(names)]} if names else {}
	if names is not None and not names:
		return {}
	rows = frappe.get_all("Server", filters=filters, fields=["name", "server_name", "server_ip"])
	return {r.name: (r.server_name or r.server_ip or r.name) for r in rows}


def servers() -> list[dict]:
	rows = frappe.get_all(
		"Server",
		filters={"owner": frappe.session.user},
		fields=[
			"name",
			"server_ip",
			"ssh_user",
			"ssh_port",
			"verify_status",
			"last_verified_at",
			"server_name",
			"traefik_domain",
			"docker_installed",
			"docker_version",
			"compose_installed",
			"compose_version",
			"traefik_deployed",
			"traefik_version",
			"last_prepared_at",
			"creation",
		],
		order_by="creation desc",
	)
	names = [r.name for r in rows]
	counts, last = {}, {}
	if names:
		for r in frappe.get_all(
			"thinkNXG Site",
			filters={"server_name": ["in", names], "docstatus": ["<", 2]},
			fields=["server_name"],
		):
			counts[r.server_name] = counts.get(r.server_name, 0) + 1
		for r in frappe.get_all(
			"Ansible Log",
			filters={"server_name": ["in", names]},
			fields=["server_name", "executed_on"],
			order_by="executed_on desc",
			limit_page_length=1000,
		):
			last.setdefault(r.server_name, r.executed_on)
	for r in rows:
		r["label"], r["badge"] = server_status(r.verify_status)
		r["sites"] = counts.get(r.name, 0)
		r["last_activity"] = last.get(r.name) or r.last_verified_at
		r["metrics"] = (frappe.cache.get_value(f"thinknxg_metrics::{r.name}") or {}).get("metrics")
	return rows


def sites() -> list[dict]:
	rows = frappe.get_list(
		"thinkNXG Site",
		filters={"docstatus": ["<", 2]},
		fields=[
			"name",
			"site_url",
			"status",
			"server_name",
			"bench_name",
			"frappe_version",
			"framework_app",
			"ssl_enabled",
			"ssl_status",
			"resource_profile",
			"ssl_expires_on",
			"updates_available",
			"last_backup_at",
			"last_upgrade",
			"last_deployed_at",
			"creation",
			"modified",
		],
		order_by="modified desc",
		limit_page_length=500,
	)
	labels = server_labels({r.server_name for r in rows if r.server_name})
	for r in rows:
		r["badge"] = SITE_STATUS.get(r.status, "")
		r["server_label"] = labels.get(r.server_name, r.server_name)
	return rows


STALL_AFTER_HOURS = 3


def _mark_stalled(rows: list[dict]) -> None:
	"""A run that has been "in progress" for hours was most likely killed (server restart, worker crash)."""
	limit = frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-STALL_AFTER_HOURS)
	for r in rows:
		if "run" in r["badge"] and r["started"] and frappe.utils.get_datetime(r["started"]) < limit:
			r["raw_status"] = r["status"]
			r["status"] = "Stalled"
			r["badge"] = "warn"


def deployments(limit: int = 200) -> list[dict]:
	"""Site upgrades, first deployments and image builds as one list, newest first."""
	labels = server_labels()
	out = []
	for r in frappe.get_list(
		"Site Upgrade",
		fields=["name", "site", "server_name", "status", "started_at", "finished_at", "creation"],
		order_by="creation desc",
		limit_page_length=limit,
	):
		out.append(
			{
				"kind": "Upgrade",
				"doctype": "Site Upgrade",
				"name": r.name,
				"target": r.site,
				"server": labels.get(r.server_name, r.server_name),
				"status": r.status,
				"badge": RUN_STATUS.get(r.status, ""),
				"started": r.started_at or r.creation,
				"finished": r.finished_at,
			}
		)
	for r in frappe.get_list(
		"Custom Image",
		fields=["name", "server_name", "build_status", "build_duration", "built_at", "creation", "modified"],
		order_by="creation desc",
		limit_page_length=limit,
	):
		out.append(
			{
				"kind": "Image build",
				"doctype": "Custom Image",
				"name": r.name,
				"target": r.name,
				"server": labels.get(r.server_name, r.server_name),
				"status": r.build_status,
				"badge": RUN_STATUS.get(r.build_status, ""),
				"started": r.creation,
				"finished": r.built_at,
				"duration": r.build_duration,
			}
		)
	for r in frappe.get_list(
		"thinkNXG Site",
		filters={"docstatus": ["<", 2], "last_deployed_at": ["is", "set"]},
		fields=["name", "site_url", "server_name", "status", "last_deployed_at"],
		order_by="last_deployed_at desc",
		limit_page_length=limit,
	):
		out.append(
			{
				"kind": "Deploy",
				"doctype": "thinkNXG Site",
				"name": r.name,
				"target": r.site_url or r.name,
				"server": labels.get(r.server_name, r.server_name),
				"status": "Successful" if r.status == "Deployed" else r.status,
				"badge": "ok" if r.status == "Deployed" else SITE_STATUS.get(r.status, ""),
				"started": r.last_deployed_at,
				"finished": r.last_deployed_at,
			}
		)
	_mark_stalled(out)
	out.sort(key=lambda d: str(d["started"] or ""), reverse=True)
	return out[:limit]


def activity(limit: int = 12) -> list[dict]:
	"""Latest events for the activity feed (Ansible runs plus deployments)."""
	events = []
	for r in frappe.get_list(
		"Ansible Log",
		fields=["name", "operation", "server_name", "status", "executed_on", "site_name"],
		order_by="executed_on desc",
		limit_page_length=limit,
	):
		tone = "ok" if r.status == "Success" else "bad" if r.status in ("Failed", "Unreachable") else "info"
		events.append(
			{
				"title": f"{r.operation} {r.status.lower()}",
				"detail": r.site_name or r.server_name or "",
				"time": r.executed_on,
				"tone": tone,
				"icon": "circle-check" if tone == "ok" else "circle-x" if tone == "bad" else "refresh-cw",
			}
		)
	for d in deployments(limit):
		tone = "ok" if d["badge"] == "ok" else "bad" if d["badge"] == "bad" else "info"
		events.append(
			{
				"title": f"{d['kind']} {d['status'].lower()}",
				"detail": d["target"],
				"time": d["finished"] or d["started"],
				"tone": tone,
				"icon": "rocket",
			}
		)
	events = [e for e in events if e["time"]]
	events.sort(key=lambda e: str(e["time"]), reverse=True)
	return events[:limit]


def dashboard_numbers(server_rows: list[dict], site_rows: list[dict], deploy_rows: list[dict]) -> dict:
	active = [s for s in server_rows if s["verify_status"] in ("Verified", "Prepared")]
	live = [s for s in site_rows if s["status"] == "Deployed"]
	ok = [d for d in deploy_rows if d["status"] in ("Successful", "Success", "Built", "Completed")]
	failed = [d for d in deploy_rows if d["badge"] == "bad"]
	return {
		"servers": len(server_rows),
		"servers_active": len(active),
		"servers_failed": len([s for s in server_rows if s["verify_status"] == "Failed"]),
		"apps": len(live),
		"apps_total": len(site_rows),
		"deploys_ok": len(ok),
		"deploys_failed": len(failed),
		"deploys_total": len(deploy_rows),
	}


def greeting(hour: int) -> str:
	return "Good morning" if hour < 12 else "Good afternoon" if hour < 18 else "Good evening"
