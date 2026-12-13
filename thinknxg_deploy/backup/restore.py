"""Restore a site from an onsite or offsite backup, with a safety backup and rollback."""

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from thinknxg_deploy.backup import service
from thinknxg_deploy.backup.service import COMPONENTS, FIELD, FILE_NAMES
from thinknxg_deploy.stack.redact import redact

SAFETY = "Safety (before restore)"
LABEL = {"database": "Database", "public": "Public files", "private": "Private files"}


def request_restore(backup_name: str, database: int, public: int, private: int, confirm: str) -> str:
	"""Validate and queue a restore. `confirm` must be the site URL, typed by the administrator."""
	backup = frappe.get_doc("Site Backup", backup_name)
	wanted = {"database": cint(database), "public": cint(public), "private": cint(private)}
	if not any(wanted.values()):
		frappe.throw(_("Select at least one component to restore."))
	if backup.status != "Completed":
		frappe.throw(_("Only completed backups can be restored."))
	for key, on in wanted.items():
		if on and backup.get(f"{FIELD[key]}_status") != "Completed":
			frappe.throw(_("This backup has no {0}.").format(LABEL[key]))
	site = frappe.get_doc("thinkNXG Site", backup.site)
	if site.docstatus != 1 or site.status != "Deployed":
		frappe.throw(_("Only deployed sites can be restored."))
	if (confirm or "").strip() != site.site_url:
		frappe.throw(_("Type the site URL to confirm the restore."))
	if frappe.db.exists("Restore Run", {"site": backup.site, "status": ["in", ["Queued", "Running"]]}):
		frappe.throw(_("A restore is already running for this site."))
	if frappe.db.exists("Site Backup", {"site": backup.site, "status": ["in", ["Queued", "Running"]]}):
		frappe.throw(_("A backup is running for this site. Try again when it has finished."))
	run = frappe.get_doc(
		{
			"doctype": "Restore Run",
			"site": backup.site,
			"site_backup": backup.name,
			"status": "Queued",
			"restore_database": wanted["database"],
			"restore_public": wanted["public"],
			"restore_private": wanted["private"],
			"requested_by": frappe.session.user,
		}
	).insert(ignore_permissions=True)
	frappe.db.set_value("Site Backup", backup.name, "in_use", 1)
	service.audit(
		"Restore Requested",
		backup.site,
		backup.name,
		", ".join(LABEL[k] for k, on in wanted.items() if on),
	)
	frappe.enqueue(
		"thinknxg_deploy.backup.restore.run_restore",
		run_name=run.name,
		queue="long",
		timeout=service.RUN_TIMEOUT + 3600,
		job_id=f"thinknxg_restore::{run.name}",
		enqueue_after_commit=True,
	)
	return run.name


def _log(run, line: str):
	run.log = ((run.log or "") + f"{now_datetime():%H:%M:%S}  {line}\n")[-20000:]


def _vars(run, site_doc, directory: str) -> dict:
	return {
		"backup_dir": directory,
		"restore_database": bool(run.restore_database),
		"restore_public": bool(run.restore_public),
		"restore_private": bool(run.restore_private),
		"db_username": site_doc.db_username or "root",
		"db_password": site_doc.get_password("db_password"),
	}


def run_restore(run_name: str):
	run = frappe.get_doc("Restore Run", run_name)
	if run.status not in ("Queued",):
		return
	settings = service.get_settings()
	site_doc = frappe.get_doc("thinkNXG Site", run.site)
	backup = frappe.get_doc("Site Backup", run.site_backup)
	run.status = "Running"
	run.started_at = now_datetime()
	_log(run, f"Restore of {backup.name} ({backup.backup_type}, {backup.backup_id}) started")
	run.save(ignore_permissions=True)
	frappe.db.commit()
	try:
		try:
			with service._lock(run.site, "onsite"), service._lock(run.site, "offsite"):
				_restore(run, backup, site_doc, settings)
		except service.LockTimeoutError:
			raise _Untouched(_("A backup is running for this site. Try again when it has finished."))
		run.status = "Completed"
		run.completed_components = ", ".join(
			LABEL[k]
			for k, f in (
				("database", "restore_database"),
				("public", "restore_public"),
				("private", "restore_private"),
			)
			if run.get(f)
		)
		_log(run, "Restore finished and the site answers")
	except _Untouched as exc:
		run.status = "Failed"
		run.error = service.clean_error(exc, settings)
		_log(run, f"Nothing was changed: {run.error}")
	except _Changed as exc:
		run.error = service.clean_error(exc, settings)
		run.status = _rollback(run, site_doc, settings)
	except Exception as exc:  # unexpected: assume the site may have been touched
		frappe.db.rollback()
		run.reload()
		run.error = service.clean_error(exc, settings)
		run.status = "Failed (partial)"
		_log(run, f"Unexpected error: {run.error}")
	finally:
		run.finished_at = now_datetime()
		run.save(ignore_permissions=True)
		frappe.db.set_value("Site Backup", backup.name, "in_use", 0)
		if run.safety_backup:
			frappe.db.set_value("Site Backup", run.safety_backup, "in_use", 0)
		service.audit("Restore Finished", run.site, backup.name, f"{run.name}: {run.status}")
		frappe.db.commit()
		_unstage(site_doc, run.name)


class _Untouched(Exception):
	"""Failed before the site was changed."""


class _Changed(Exception):
	"""Failed after the site may have been changed."""


def _restore(run, backup, site_doc, settings):
	if backup.backup_type == "Offsite":
		directory = _download(run, backup, site_doc, settings)
	else:
		directory = backup.storage_path
		if not directory:
			raise _Untouched(_("The backup files are no longer on the server."))
	_log(run, "Taking a safety backup of the current site")
	run.save(ignore_permissions=True)
	frappe.db.commit()
	safety = service.create_record(run.site, "Onsite", SAFETY, enqueue=False, _during_restore=True)
	run.safety_backup = safety
	run.save(ignore_permissions=True)
	frappe.db.commit()
	service._execute(frappe.get_doc("Site Backup", safety), settings)
	if frappe.db.get_value("Site Backup", safety, "status") != "Completed":
		raise _Untouched(_("The safety backup failed, so the restore was not started."))
	frappe.db.set_value("Site Backup", safety, "in_use", 1)
	_log(run, f"Safety backup {safety} completed")
	run.save(ignore_permissions=True)
	frappe.db.commit()
	_log(run, "Restoring")
	try:
		site_doc._run("restore_site.yml", _vars(run, site_doc, directory), timeout=service.RUN_TIMEOUT)
	except Exception as exc:
		text = str(exc)
		if "Restore failed at" in text:
			raise _Changed(text) from None
		raise _Untouched(text) from None
	return directory


def _download(run, backup, site_doc, settings) -> str:
	storage = service.get_storage(settings)
	downloads = []
	for key in COMPONENTS:
		if not run.get(
			{"database": "restore_database", "public": "restore_public", "private": "restore_private"}[key]
		):
			continue
		obj = backup.get(f"{FIELD[key]}_key")
		if not obj:
			raise _Untouched(_("The backup has no object for {0}.").format(LABEL[key]))
		downloads.append(
			{
				"component": key,
				"url": storage.presign_get(obj, FILE_NAMES[key]),
				"size": backup.get(f"{FIELD[key]}_size"),
				"sha256": backup.get(f"{FIELD[key]}_sha256"),
			}
		)
	_log(run, "Downloading the backup from object storage to the server")
	run.save(ignore_permissions=True)
	frappe.db.commit()
	plan = {
		"id": backup.backup_id,
		"site": site_doc.site_url,
		"timeout": cint(settings.upload_timeout) or 300,
		"downloads": downloads,
	}
	try:
		service._ops(
			site_doc,
			{"action": "fetch", "target": "offsite", "run_id": run.name, "plan_json": plan},
			timeout=service.RUN_TIMEOUT,
		)
	except Exception as exc:
		raise _Untouched(str(exc)) from None
	return f"/home/{site_doc.bench_name}/backups/restore-staging/{run.name}"


def _unstage(site_doc, run_name: str):
	try:
		service._ops(site_doc, {"action": "unstage", "target": "offsite", "run_id": run_name}, timeout=600)
	except Exception:
		pass


def _rollback(run, site_doc, settings) -> str:
	"""Put the site back from the safety backup. Never reports a half-done restore as success."""
	if not run.safety_backup:
		_log(run, "No safety backup exists to roll back to")
		return "Failed (partial)"
	safety = frappe.get_doc("Site Backup", run.safety_backup)
	_log(run, f"Restore failed: {run.error[:300]}. Rolling back from {safety.name}")
	rollback_vars = {
		"backup_dir": safety.storage_path,
		"restore_database": bool(run.restore_database),
		"restore_public": bool(run.restore_public and safety.public_status == "Completed"),
		"restore_private": bool(run.restore_private and safety.private_status == "Completed"),
		"db_username": site_doc.db_username or "root",
		"db_password": site_doc.get_password("db_password"),
	}
	if not any(
		(rollback_vars["restore_database"], rollback_vars["restore_public"], rollback_vars["restore_private"])
	):
		return "Failed (partial)"
	try:
		site_doc._run("restore_site.yml", rollback_vars, timeout=service.RUN_TIMEOUT)
	except Exception as exc:
		_log(
			run,
			f"Rollback failed: {redact(str(exc), [])[:300]}. Restore the safety backup {safety.name} manually.",
		)
		return "Failed (partial)"
	_log(run, "Rollback finished: the site is back in its previous state")
	return "Failed (rolled back)"
