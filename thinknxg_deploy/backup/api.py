"""Whitelisted backup and restore APIs. Every call checks access to the site first."""

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from thinknxg_deploy.backup import downloads, restore, service
from thinknxg_deploy.backup.service import COMPONENTS, FIELD
from thinknxg_deploy.stack.redact import redact

LIST_FIELDS = [
	"name",
	"site",
	"site_url",
	"backup_type",
	"trigger",
	"status",
	"verification_status",
	"backup_id",
	"db_status",
	"public_status",
	"private_status",
	"db_size",
	"public_size",
	"private_size",
	"total_size",
	"storage_provider",
	"bucket",
	"storage_path",
	"db_key",
	"public_key",
	"private_key",
	"attempts",
	"next_retry_at",
	"started_at",
	"completed_at",
	"duration_seconds",
	"upload_seconds",
	"in_use",
	"error",
	"creation",
]


def _site(site: str, ptype: str = "read") -> str:
	frappe.has_permission("thinkNXG Site", ptype, doc=site, throw=True)
	return site


def _backup(name: str, ptype: str = "read"):
	doc = frappe.get_doc("Site Backup", name)
	_site(doc.site, ptype)
	return doc


def _err(exc) -> str:
	return service.clean_error(exc)


@frappe.whitelist()
def list_backups(
	site: str, backup_type: str | None = None, include_deleted: int = 0, limit: int = 50
) -> list[dict]:
	_site(site)
	filters = {"site": site}
	if backup_type in ("Onsite", "Offsite"):
		filters["backup_type"] = backup_type
	if not cint(include_deleted):
		filters["status"] = ["!=", "Deleted"]
	return frappe.get_all(
		"Site Backup",
		filters=filters,
		fields=LIST_FIELDS,
		order_by="creation desc",
		limit_page_length=min(cint(limit) or 50, 200),
	)


@frappe.whitelist(methods=["POST"])
def start_backup(site: str, backup_type: str = "Onsite") -> dict:
	"""Queue a manual backup. backup_type: Onsite, Offsite or Both. Returns the job ids."""
	_site(site, "write")
	types = ["Onsite", "Offsite"] if backup_type == "Both" else [backup_type]
	settings = service.get_settings()
	jobs = []
	for t in types:
		if t not in ("Onsite", "Offsite"):
			frappe.throw(_("Invalid backup type"))
		if t == "Offsite" and not settings.offsite_enabled:
			frappe.throw(
				_("Offsite backups are not enabled. Configure object storage in Backup Settings first.")
			)
		if t == "Onsite" and not settings.onsite_enabled:
			frappe.throw(_("Onsite backups are disabled in Backup Settings."))
		jobs.append({"backup": service.create_record(site, t, "Manual"), "backup_type": t})
	return {"jobs": jobs}


@frappe.whitelist(methods=["POST"])
def clean_old_backups(site: str) -> dict:
	"""Delete the oldest older-style backups of a site now (the daily job does this too)."""
	_site(site, "write")
	out = service.prune_legacy(site)
	return {"removed": len(out["removed"]), "freed_bytes": out["freed_bytes"]}


@frappe.whitelist()
def backup_status(backup: str) -> dict:
	doc = _backup(backup)
	return {k: doc.get(k) for k in LIST_FIELDS} | {"log": doc.log}


@frappe.whitelist(methods=["POST"])
def verify_backup(backup: str) -> dict:
	_backup(backup, "write")
	return service.verify(backup)


@frappe.whitelist(methods=["POST"])
def delete_backup(backup: str) -> dict:
	_backup(backup, "write")
	service.delete_backup(backup)
	return {"deleted": backup}


@frappe.whitelist(methods=["POST"])
def request_download(backup: str, component: str = "database") -> dict:
	"""Offsite: a signed URL. Onsite: stages the file and returns a token to poll."""
	doc = _backup(backup)
	if doc.status != "Completed":
		frappe.throw(_("Only completed backups can be downloaded."))
	if component not in COMPONENTS:
		frappe.throw(_("Invalid component"))
	if doc.get(f"{FIELD[component]}_status") != "Completed":
		frappe.throw(_("This backup has no {0} file.").format(component))
	if doc.backup_type == "Offsite":
		result = downloads.offsite_url(doc, component)
		service.audit("Download Link", doc.site, doc.name, component)
		return result
	return downloads.start_staging(doc, component)


@frappe.whitelist()
def download_status(token: str) -> dict:
	state = downloads.get_state(token)
	if state.get("user") != frappe.session.user:
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	return {
		"status": state["status"],
		"error": state.get("error"),
		"url": f"/api/method/thinknxg_deploy.backup.api.download_file?token={token}"
		if state["status"] == "Ready"
		else None,
	}


@frappe.whitelist()
def download_file(token: str):
	return downloads.stream(token)


@frappe.whitelist(methods=["POST"])
def restore_backup(
	backup: str, database: int = 0, public: int = 0, private: int = 0, confirm: str = ""
) -> dict:
	doc = _backup(backup, "write")
	return {"restore": restore.request_restore(doc.name, database, public, private, confirm)}


@frappe.whitelist()
def restore_status(restore_run: str) -> dict:
	run = frappe.get_doc("Restore Run", restore_run)
	_site(run.site)
	return {
		k: run.get(k)
		for k in (
			"name",
			"site",
			"site_backup",
			"status",
			"safety_backup",
			"started_at",
			"finished_at",
			"completed_components",
			"error",
			"log",
		)
	}


@frappe.whitelist()
def list_restores(site: str, limit: int = 20) -> list[dict]:
	_site(site)
	return frappe.get_all(
		"Restore Run",
		filters={"site": site},
		fields=[
			"name",
			"site_backup",
			"status",
			"restore_database",
			"restore_public",
			"restore_private",
			"safety_backup",
			"started_at",
			"finished_at",
			"requested_by",
			"error",
		],
		order_by="creation desc",
		limit_page_length=min(cint(limit) or 20, 100),
	)


@frappe.whitelist()
def site_overview(site: str) -> dict:
	"""Schedule, last success and failures for one site (database only, no SSH)."""
	_site(site)
	settings = service.get_settings()
	data = service.schedule_for(site, settings)
	data["settings"] = {
		"enabled": bool(settings.enabled),
		"onsite_interval_hours": settings.onsite_interval_hours,
		"offsite_interval_hours": settings.offsite_interval_hours,
		"onsite_retention": settings.onsite_retention,
		"offsite_retention": settings.offsite_retention,
		"offsite_configured": bool(settings.bucket and settings.access_key),
	}
	return data


@frappe.whitelist()
def overview() -> list[dict]:
	"""One row per deployed site the user may see."""
	rows = frappe.get_list(
		"thinkNXG Site",
		filters={"docstatus": 1, "status": "Deployed"},
		fields=["name", "site_url", "server_name"],
	)
	settings = service.get_settings()
	for r in rows:
		r.update(service.schedule_for(r["name"], settings))
	return rows


@frappe.whitelist()
def disk_space(site: str) -> dict:
	"""Free disk space on the site's server (cached for ten minutes)."""
	_site(site)
	key = f"thinknxg_backup_space::{site}"
	cached = frappe.cache.get_value(key)
	if cached:
		return cached
	try:
		result = service._ops(frappe.get_doc("thinkNXG Site", site), {"action": "space"}, timeout=120)
		info = service._marker(result, "free_mb")
		out = {
			"free_mb": info.get("free_mb"),
			"total_mb": info.get("total_mb"),
			"checked_at": str(now_datetime()),
		}
	except Exception as exc:
		return {"error": _err(exc)}
	frappe.cache.set_value(key, out, expires_in_sec=600)
	return out


@frappe.whitelist()
def storage_status() -> dict:
	"""Connectivity of the offsite storage (System Manager only, cached for five minutes)."""
	frappe.only_for("System Manager")
	key = "thinknxg_backup_storage_status"
	cached = frappe.cache.get_value(key)
	if cached:
		return cached
	settings = service.get_settings()
	if not (settings.bucket and settings.access_key):
		return {"configured": False}
	try:
		out = {"configured": True, "ok": True, **service.get_storage(settings).test_connection()}
	except Exception as exc:
		out = {"configured": True, "ok": False, "error": _err(exc)}
	frappe.cache.set_value(key, out, expires_in_sec=300)
	return out
