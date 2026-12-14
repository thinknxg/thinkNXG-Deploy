"""Backup orchestration: onsite and offsite backups, retention, scheduling.

Onsite and offsite backups are independent: each is its own `Site Backup`
record with its own bench backup run, lock, schedule, retries and retention.

Where the work happens:
  hosting server   bench backup, gzip, checksums, signed-URL upload  (backup_ops.py)
  Deploy manager   storage credentials, multipart control, metadata, scheduling
"""

from datetime import datetime

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, now_datetime, time_diff_in_seconds
from frappe.utils.synchronization import LockTimeoutError, filelock

from thinknxg_deploy.backup import policy
from thinknxg_deploy.backup.s3 import S3Config, Storage, StorageError, object_key, plan_parts
from thinknxg_deploy.stack.redact import redact
from thinknxg_deploy.utils.ansible_runner import extract_marker

MARKER = "THINKNXG_BACKUP_OPS"
COMPONENTS = ("database", "public", "private")
FILE_NAMES = {
	"database": "database.sql.gz",
	"public": "public-files.tar.gz",
	"private": "private-files.tar.gz",
}
FIELD = {"database": "db", "public": "public", "private": "private"}
RUN_TIMEOUT = 6 * 3600
SETTINGS = "Backup Settings"


class BackupBusy(Exception):
	pass


# ---------------------------------------------------------------- settings
def get_settings():
	return frappe.get_single(SETTINGS)


def storage_config(settings=None) -> S3Config:
	s = settings or get_settings()
	return S3Config(
		provider=s.storage_provider or "AWS S3",
		endpoint_url=(s.endpoint_url or "").strip(),
		region=(s.region or "").strip(),
		bucket=(s.bucket or "").strip(),
		access_key=(s.access_key or "").strip(),
		secret_key=s.get_password("secret_key", raise_exception=False) or "",
		path_style=bool(s.path_style),
		connect_timeout=cint(s.connect_timeout) or 10,
		read_timeout=cint(s.upload_timeout) or 300,
		part_size_mb=cint(s.part_size_mb) or 16,
		sse=s.server_side_encryption or "",
		kms_key_id=(s.kms_key_id or "").strip(),
		prefix=(s.key_prefix or "backups").strip("/"),
		upload_link_minutes=cint(s.presign_expiry_minutes) or 360,
		download_link_minutes=cint(s.download_link_minutes) or 15,
	)


def get_storage(settings=None) -> Storage:
	return Storage(storage_config(settings))


def _secrets(settings=None) -> list[str]:
	s = settings or get_settings()
	return [s.get_password("secret_key", raise_exception=False), (s.access_key or "").strip()]


def clean_error(exc, settings=None) -> str:
	return redact(frappe.utils.cstr(exc), [x for x in _secrets(settings) if x])[:1500]


# ---------------------------------------------------------------- audit
def audit(action: str, site: str = "", backup: str = "", detail: str = ""):
	"""Append-only audit trail. Never pass secrets in `detail`."""
	try:
		frappe.get_doc(
			{
				"doctype": "Backup Audit Log",
				"timestamp": now_datetime(),
				"user": frappe.session.user,
				"action": action,
				"site": site,
				"backup": backup,
				"detail": (detail or "")[:500],
			}
		).insert(ignore_permissions=True)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Backup audit log failed")


# ---------------------------------------------------------------- helpers
def _marker(result: dict, key: str | None = None) -> dict:
	"""The last THINKNXG_BACKUP_OPS payload (optionally the last one that has `key`)."""
	found = [p for p in extract_marker(result, MARKER) if isinstance(p, dict)]
	if key:
		found = [p for p in found if key in p]
	return found[-1] if found else {}


def _site(name: str):
	return frappe.get_doc("thinkNXG Site", name)


def _ops(site_doc, extra: dict, timeout: int = 3600) -> dict:
	"""Run backup_ops.yml for a site and return the playbook result."""
	return site_doc._run("backup_ops.yml", extra, timeout=timeout)


def _lock(site: str, kind: str):
	return filelock(f"thinknxg_backup_{frappe.scrub(site)}_{kind}", timeout=0)


def _restore_active(site: str) -> bool:
	return bool(frappe.db.exists("Restore Run", {"site": site, "status": ["in", ["Queued", "Running"]]}))


def _taken_ids(site: str) -> set[str]:
	return set(frappe.get_all("Site Backup", filters={"site": site}, pluck="backup_id"))


def create_record(
	site: str,
	backup_type: str,
	trigger: str = "Scheduled",
	enqueue: bool = True,
	_during_restore: bool = False,
) -> str:
	"""Create a queued Site Backup. Refuses when one is already queued/running for the site and type."""
	if backup_type not in ("Onsite", "Offsite"):
		frappe.throw(_("Invalid backup type"))
	site_doc = _site(site)
	if site_doc.docstatus != 1 or site_doc.status != "Deployed":
		frappe.throw(_("Only deployed sites can be backed up."))
	if not _during_restore and _restore_active(site):
		frappe.throw(_("A restore is running for this site."))
	existing = frappe.db.get_value(
		"Site Backup",
		{"site": site, "backup_type": backup_type, "status": ["in", ["Queued", "Running"]]},
		"name",
	)
	if existing:
		frappe.throw(
			_("A {0} backup is already queued or running for this site ({1}).").format(backup_type, existing)
		)
	doc = frappe.get_doc(
		{
			"doctype": "Site Backup",
			"site": site,
			"site_url": site_doc.site_url,
			"bench_name": site_doc.bench_name,
			"backup_type": backup_type,
			"trigger": trigger,
			"status": "Queued",
			"backup_id": policy.new_backup_id(datetime.utcnow(), _taken_ids(site)),
		}
	).insert(ignore_permissions=True)
	if enqueue:
		enqueue_run(doc.name)
	return doc.name


def enqueue_run(name: str):
	job = frappe.enqueue(
		"thinknxg_deploy.backup.service.run_backup",
		backup_name=name,
		queue="long",
		timeout=RUN_TIMEOUT + 600,
		job_id=f"thinknxg_backup::{name}::{cint(frappe.db.get_value('Site Backup', name, 'attempts'))}",
		enqueue_after_commit=True,
	)
	frappe.db.set_value("Site Backup", name, "job_id", getattr(job, "id", None) or "", update_modified=False)


def _log(doc, line: str):
	doc.log = ((doc.log or "") + f"{now_datetime():%H:%M:%S}  {line}\n")[-20000:]


# ---------------------------------------------------------------- run a backup
def run_backup(backup_name: str):
	"""Background job: execute one Site Backup record. Safe to call twice."""
	doc = frappe.get_doc("Site Backup", backup_name)
	if doc.status in ("Completed", "Deleted"):
		return
	settings = get_settings()
	try:
		with _lock(doc.site, doc.backup_type.lower()):
			frappe.db.commit()  # release row locks while the long job runs
			doc.reload()
			if doc.status in ("Completed", "Deleted"):
				return
			_execute(doc, settings)
	except LockTimeoutError:
		doc.reload()
		doc.status = "Failed"
		doc.next_retry_at = None
		doc.error = _("Another {0} backup was already running for this site.").format(doc.backup_type)
		doc.save(ignore_permissions=True)
		frappe.db.commit()


def _execute(doc, settings):
	started = now_datetime()
	doc.status = "Running"
	doc.started_at = started
	doc.attempts = cint(doc.attempts) + 1
	doc.error = ""
	doc.next_retry_at = None
	_log(doc, f"Attempt {doc.attempts} started ({doc.backup_type})")
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	site_doc = _site(doc.site)
	try:
		if site_doc.status != "Deployed":
			raise frappe.ValidationError(_("The site is not deployed."))
		if doc.trigger != "Safety (before restore)" and _restore_active(doc.site):
			raise frappe.ValidationError(_("A restore is running for this site."))
		if doc.backup_type == "Onsite":
			_run_onsite(doc, site_doc, settings)
		else:
			_run_offsite(doc, site_doc, settings)
		doc.status = "Completed"
		doc.completed_at = now_datetime()
		doc.duration_seconds = round(time_diff_in_seconds(doc.completed_at, started), 1)
		_log(doc, f"Completed in {doc.duration_seconds}s")
		doc.save(ignore_permissions=True)
		audit(
			"Backup Created",
			doc.site,
			doc.name,
			f"{doc.backup_type}, {doc.total_size or 0:.0f} bytes, {doc.trigger}",
		)
		frappe.db.commit()
	except Exception as exc:
		frappe.db.rollback()
		_fail(doc, exc, settings)
		return
	try:
		apply_retention(doc.site, settings, site_doc, doc.backup_type)
	except Exception:
		frappe.log_error(
			redact(frappe.get_traceback(), [x for x in _secrets(settings) if x]), "Backup retention"
		)
	frappe.db.commit()


def _fail(doc, exc, settings, interrupted: bool = False):
	doc.reload()
	doc.status = "Interrupted" if interrupted else "Failed"
	doc.error = clean_error(exc, settings)
	doc.completed_at = now_datetime()
	if doc.started_at:
		doc.duration_seconds = round(time_diff_in_seconds(doc.completed_at, doc.started_at), 1)
	doc.db_status = doc.db_status if doc.db_status == "Completed" else "Failed"
	attempts = cint(doc.attempts)
	if doc.trigger == "Scheduled" and attempts <= cint(settings.retry_attempts):
		delay = policy.retry_delay_minutes(cint(settings.retry_backoff_minutes) or 15, attempts)
		doc.next_retry_at = add_to_date(now_datetime(), minutes=delay)
		_log(
			doc,
			f"Failed: {doc.error[:300]}. Retry {attempts} of {cint(settings.retry_attempts)} in {delay} min",
		)
	else:
		doc.next_retry_at = None
		_log(doc, f"Failed: {doc.error[:300]}")
	doc.save(ignore_permissions=True)
	audit("Backup Failed", doc.site, doc.name, doc.error[:300])
	frappe.log_error(doc.error, f"Backup failed: {doc.site}")
	frappe.db.commit()


def _apply_components(doc, comps: dict, verified: bool):
	total = 0
	for key in COMPONENTS:
		f = FIELD[key]
		entry = comps.get(key)
		if entry:
			doc.set(f"{f}_status", "Completed")
			doc.set(f"{f}_size", entry["size"])
			doc.set(f"{f}_sha256", entry["sha256"])
			total += entry["size"]
		else:
			doc.set(f"{f}_status", "Skipped" if key != "database" else "Failed")
	doc.total_size = total
	doc.verification_status = "Verified" if verified else "Not Verified"


def _run_onsite(doc, site_doc, settings):
	_log(doc, "Creating the onsite backup on the hosting server")
	result = _ops(
		site_doc,
		{
			"action": "create",
			"target": "onsite",
			"backup_id": doc.backup_id,
			"verify_backup": cint(settings.verify_after_backup),
			"min_free_mb": cint(settings.min_free_space_mb),
		},
		timeout=RUN_TIMEOUT,
	)
	info = _marker(result, "components")
	if not info.get("components") or "database" not in info["components"]:
		raise Exception(_("The backup did not produce a database file."))
	_apply_components(doc, info["components"], bool(info.get("verified")))
	doc.storage_path = info.get("dir")
	for key in COMPONENTS:
		if info["components"].get(key):
			doc.set(f"{FIELD[key]}_key", f"{info['dir']}/{FILE_NAMES[key]}")
	_log(doc, f"Stored in {doc.storage_path}")


def _run_offsite(doc, site_doc, settings):
	storage = get_storage(settings)
	cfg = storage.cfg
	_log(doc, "Creating the backup artifacts on the hosting server")
	started_upload = None
	pending: dict[str, tuple[str, str]] = {}  # component -> (key, upload_id)
	try:
		result = _ops(
			site_doc,
			{
				"action": "create",
				"target": "offsite",
				"backup_id": doc.backup_id,
				"verify_backup": 1,
				"min_free_mb": cint(settings.min_free_space_mb),
			},
			timeout=RUN_TIMEOUT,
		)
		info = _marker(result, "components")
		comps = info.get("components") or {}
		if "database" not in comps:
			raise Exception(_("The backup did not produce a database file."))
		_log(doc, "Uploading to " + (cfg.provider or "object storage"))
		started_upload = now_datetime()
		plan = {"timeout": cint(settings.upload_timeout) or 300, "components": {}}
		sizes = {}
		for key, entry in comps.items():
			size = entry["size"]
			part_size, count = plan_parts(size, cfg.part_size_mb * 1024 * 1024)
			obj = object_key(cfg.prefix, doc.site_url, doc.backup_id, FILE_NAMES[key])
			upload_id = storage.start_upload(obj, entry["sha256"])
			pending[key] = (obj, upload_id)
			plan["components"][key] = {
				"part_size": part_size,
				"parts": storage.presign_parts(obj, upload_id, count),
			}
			sizes[key] = size
		up = _ops(
			site_doc,
			{"action": "upload", "target": "offsite", "backup_id": doc.backup_id, "plan_json": plan},
			timeout=RUN_TIMEOUT,
		)
		etags = _marker(up, "etags").get("etags") or {}
		for key, (obj, upload_id) in list(pending.items()):
			parts = sorted(etags.get(key) or [], key=lambda p: p["PartNumber"])
			if not parts:
				raise Exception(_("The upload of {0} returned no parts.").format(FILE_NAMES[key]))
			_retry(lambda: storage.complete(obj, upload_id, parts))
			pending.pop(key)
			if not _retry(lambda: storage.verify_object(obj, sizes[key])):
				raise Exception(
					_("Verification failed: {0} is missing or has the wrong size in the bucket.").format(obj)
				)
			doc.set(f"{FIELD[key]}_key", obj)
		doc.upload_seconds = round(time_diff_in_seconds(now_datetime(), started_upload), 1)
		_apply_components(doc, comps, True)
		doc.storage_provider = cfg.provider
		doc.bucket = cfg.bucket
		_log(doc, f"Uploaded and verified {len(comps)} files in {doc.upload_seconds}s")
	except Exception:
		for obj, upload_id in pending.values():
			storage.abort(obj, upload_id)
		raise
	finally:
		try:
			_cleanup_staging(site_doc, doc.backup_id)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Offsite staging clean-up")


def _cleanup_staging(site_doc, backup_id: str):
	"""Remove the temporary artifacts of an offsite backup from the hosting server."""
	try:
		_ops(site_doc, {"action": "delete", "target": "offsite", "backup_id": backup_id}, timeout=600)
	except Exception:  # a partial folder may be left: the periodic clean-up removes it
		frappe.log_error(frappe.get_traceback(), "Offsite staging delete")


def _retry(fn, attempts: int = 3):
	import time

	last = None
	for i in range(attempts):
		try:
			return fn()
		except StorageError as exc:
			last = exc
			time.sleep(2**i)
	raise last


# ---------------------------------------------------------------- retention
def apply_retention(site: str, settings=None, site_doc=None, backup_type: str = "Onsite") -> list[str]:
	"""Delete the oldest backups of one type beyond the limit. Per site, never the latest good one."""
	settings = settings or get_settings()
	offsite = backup_type == "Offsite"
	keep = max(cint(settings.offsite_retention if offsite else settings.onsite_retention), 1)
	rows = frappe.get_all(
		"Site Backup",
		filters={"site": site, "backup_type": backup_type, "status": "Completed"},
		fields=["name", "backup_id", "status", "in_use", "completed_at", "creation"],
	)
	for r in rows:
		r["completed_at"] = get_datetime(r["completed_at"] or r["creation"])
	prunable = policy.select_prunable(rows, keep)
	if not prunable:
		return []
	if not offsite:
		site_doc = site_doc or _site(site)
	storage = get_storage(settings) if offsite else None
	removed = []
	for row in prunable:
		fresh = frappe.db.get_value("Site Backup", row["name"], ["in_use", "status"], as_dict=True)
		if not fresh or fresh.in_use or fresh.status != "Completed":
			continue
		try:
			if offsite:
				doc = frappe.get_doc("Site Backup", row["name"])
				for key in COMPONENTS:
					obj = doc.get(f"{FIELD[key]}_key")
					if obj:
						storage.delete(obj)
			else:
				_ops(
					site_doc,
					{"action": "delete", "target": "onsite", "backup_id": row["backup_id"]},
					timeout=900,
				)
		except Exception as exc:
			frappe.log_error(clean_error(exc, settings), f"Retention could not delete {row['name']}")
			continue
		_mark_deleted(row["name"])
		audit("Retention Cleanup", site, row["name"], f"{backup_type}: kept the newest {keep}")
		removed.append(row["name"])
	if not offsite:
		try:
			_ops(site_doc, {"action": "clean", "target": "onsite", "older_than_hours": 24}, timeout=600)
		except Exception:
			pass
	return removed


def _legacy_id(path: str | None) -> str | None:
	last = (path or "").rstrip("/").split("/")[-1]
	return last if last.isdigit() and len(last) == 14 else None


def protected_legacy_ids(site: str) -> list[str]:
	"""Older-style backups that must stay: the site's last one, and any an upgrade rollback needs."""
	ids = {_legacy_id(frappe.db.get_value("thinkNXG Site", site, "last_backup_path"))}
	upgrades = frappe.get_all(
		"Site Upgrade",
		filters={"site": site},
		fields=["backup_path", "status"],
		order_by="creation desc",
		limit_page_length=50,
	)
	for i, up in enumerate(upgrades):
		# the newest upgrade can still be rolled back; any unfinished one needs its backup
		if i == 0 or up.status not in ("Completed", "Failed", "Rolled Back", "Draft"):
			ids.add(_legacy_id(up.backup_path))
	return sorted(i for i in ids if i)


def prune_legacy(site: str, settings=None) -> dict:
	"""Delete the oldest backups made by Back Up Now and before upgrades or migrations."""
	settings = settings or get_settings()
	site_doc = _site(site)
	if site_doc.status != "Deployed":
		return {"removed": [], "freed_bytes": 0}
	keep = max(cint(settings.legacy_retention) or 3, 1)
	result = _ops(
		site_doc,
		{"action": "prune_legacy", "keep_count": keep, "protect_ids": ",".join(protected_legacy_ids(site))},
		timeout=900,
	)
	out = _marker(result)
	removed = out.get("removed") or []
	if removed:
		audit(
			"Retention Cleanup",
			site,
			"",
			f"removed {len(removed)} older-style backup(s), freed {cint(out.get('freed_bytes'))} bytes",
		)
	return {"removed": removed, "freed_bytes": cint(out.get("freed_bytes"))}


def prune_legacy_all():
	"""Daily: one site's problem never stops the others."""
	settings = get_settings()
	for site in frappe.get_all("thinkNXG Site", filters={"docstatus": 1, "status": "Deployed"}, pluck="name"):
		try:
			prune_legacy(site, settings)
		except Exception as exc:
			frappe.log_error(clean_error(exc, settings), f"Older-style backup clean-up failed for {site}")


def _mark_deleted(name: str):
	frappe.db.set_value(
		"Site Backup",
		name,
		{
			"status": "Deleted",
			"db_key": "",
			"public_key": "",
			"private_key": "",
			"storage_path": "",
			"next_retry_at": None,
		},
	)


# ---------------------------------------------------------------- verification / deletion
def verify(name: str) -> dict:
	doc = frappe.get_doc("Site Backup", name)
	if doc.status != "Completed":
		frappe.throw(_("Only completed backups can be verified."))
	site_doc = _site(doc.site)
	if doc.backup_type == "Onsite":
		try:
			_ops(site_doc, {"action": "verify", "target": "onsite", "backup_id": doc.backup_id}, timeout=3600)
			ok = True
		except Exception as exc:
			ok, doc.error = False, clean_error(exc)
	else:
		storage = get_storage()
		ok = all(
			storage.verify_object(doc.get(f"{FIELD[k]}_key"), doc.get(f"{FIELD[k]}_size"))
			for k in COMPONENTS
			if doc.get(f"{FIELD[k]}_status") == "Completed"
		)
	doc.verification_status = "Verified" if ok else "Failed"
	doc.save(ignore_permissions=True)
	return {"verified": ok, "verification_status": doc.verification_status}


def delete_backup(name: str):
	doc = frappe.get_doc("Site Backup", name)
	if doc.status in ("Queued", "Running"):
		frappe.throw(_("The backup is still running."))
	if doc.in_use or frappe.db.exists(
		"Restore Run", {"site_backup": name, "status": ["in", ["Queued", "Running"]]}
	):
		frappe.throw(_("The backup is being used by a restore."))
	if doc.status == "Completed":
		if doc.backup_type == "Onsite":
			_ops(
				_site(doc.site),
				{"action": "delete", "target": "onsite", "backup_id": doc.backup_id},
				timeout=900,
			)
		else:
			storage = get_storage()
			for key in COMPONENTS:
				obj = doc.get(f"{FIELD[key]}_key")
				if obj:
					storage.delete(obj)
	_mark_deleted(name)
	audit("Delete", doc.site, name, doc.backup_type)


# ---------------------------------------------------------------- scheduler
def _reference_time(site: str, backup_type: str, interval: float, settings) -> datetime | None:
	"""Time the last backup counted from: its completion, or its last exhausted failure."""
	last_ok = frappe.db.get_value(
		"Site Backup",
		{
			"site": site,
			"backup_type": backup_type,
			"status": "Completed",
			"trigger": ["!=", "Safety (before restore)"],
		},
		"completed_at",
		order_by="completed_at desc",
	)
	last_bad = frappe.db.get_value(
		"Site Backup",
		{
			"site": site,
			"backup_type": backup_type,
			"status": ["in", ["Failed", "Interrupted"]],
			"trigger": "Scheduled",
			"next_retry_at": ["is", "not set"],
		},
		"completed_at",
		order_by="completed_at desc",
	)
	stamps = [get_datetime(x) for x in (last_ok, last_bad) if x]
	return max(stamps) if stamps else None


def schedule_for(site: str, settings=None) -> dict:
	"""Last success and next scheduled time per backup type, for monitoring."""
	settings = settings or get_settings()
	out = {}
	for btype, on, hours in (
		("Onsite", settings.onsite_enabled, settings.onsite_interval_hours),
		("Offsite", settings.offsite_enabled, settings.offsite_interval_hours),
	):
		last = frappe.db.get_value(
			"Site Backup",
			{"site": site, "backup_type": btype, "status": "Completed"},
			["name", "completed_at", "total_size", "duration_seconds", "upload_seconds"],
			as_dict=True,
			order_by="completed_at desc",
		)
		ref = _reference_time(site, btype, cint(hours) or 24, settings)
		out[btype.lower()] = {
			"enabled": bool(settings.enabled and on),
			"last_success": last.completed_at if last else None,
			"last_size": last.total_size if last else None,
			"last_duration": last.duration_seconds if last else None,
			"last_upload_seconds": last.upload_seconds if last else None,
			"next_due": policy.next_due(ref, cint(hours) or 24, now_datetime())
			if settings.enabled and on
			else None,
			"failed_7d": frappe.db.count(
				"Site Backup",
				{
					"site": site,
					"backup_type": btype,
					"status": ["in", ["Failed", "Interrupted"]],
					"creation": [">", add_to_date(now_datetime(), days=-7)],
				},
			),
		}
	return out


def tick():
	"""Scheduler entry (every 15 minutes). One site's problem never stops the others."""
	settings = get_settings()
	if not settings.enabled:
		return
	mark_interrupted(settings)
	now = now_datetime()
	sites = frappe.get_all(
		"thinkNXG Site", filters={"docstatus": 1, "status": "Deployed"}, fields=["name"], pluck="name"
	)
	for site in sites:
		for btype, on, hours in (
			("Onsite", settings.onsite_enabled, settings.onsite_interval_hours),
			("Offsite", settings.offsite_enabled, settings.offsite_interval_hours),
		):
			if not on:
				continue
			try:
				if frappe.db.exists(
					"Site Backup",
					{"site": site, "backup_type": btype, "status": ["in", ["Queued", "Running"]]},
				) or frappe.db.exists(
					"Site Backup",
					{"site": site, "backup_type": btype, "status": "Failed", "next_retry_at": ["is", "set"]},
				):
					continue  # running, or waiting for its retry
				if policy.is_due(
					_reference_time(site, btype, cint(hours) or 24, settings), cint(hours) or 24, now
				):
					create_record(site, btype, "Scheduled")
					frappe.db.commit()
			except Exception:
				frappe.db.rollback()
				frappe.log_error(frappe.get_traceback(), f"Backup scheduling failed for {site}")
	process_retries(settings)
	cleanup_downloads()


def mark_interrupted(settings=None):
	"""Runs that never finished (worker or server restarted) become Interrupted and retry."""
	settings = settings or get_settings()
	limit = add_to_date(now_datetime(), hours=-(cint(settings.stale_after_hours) or 6))
	for row in frappe.get_all(
		"Site Backup",
		filters={"status": "Running", "started_at": ["<", limit]},
		fields=["name"],
	):
		doc = frappe.get_doc("Site Backup", row.name)
		_fail(doc, _("The backup did not finish and was marked as interrupted."), settings, interrupted=True)


def process_retries(settings=None):
	settings = settings or get_settings()
	for row in frappe.get_all(
		"Site Backup",
		filters={
			"status": ["in", ["Failed", "Interrupted"]],
			"trigger": "Scheduled",
			"next_retry_at": ["<=", now_datetime()],
		},
		fields=["name", "site"],
	):
		try:
			if _site(row.site).status != "Deployed":
				frappe.db.set_value("Site Backup", row.name, "next_retry_at", None)
				continue
			frappe.db.set_value("Site Backup", row.name, {"status": "Queued", "next_retry_at": None})
			enqueue_run(row.name)
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(frappe.get_traceback(), f"Backup retry could not be queued: {row.name}")


def cleanup_downloads():
	from thinknxg_deploy.backup import downloads

	downloads.cleanup_expired()


def abort_stale_uploads():
	"""Daily: abort multipart uploads left behind by interrupted offsite backups."""
	settings = get_settings()
	if not (settings.enabled and settings.offsite_enabled):
		return
	try:
		get_storage(settings).abort_stale_uploads(24)
	except Exception:
		frappe.log_error(clean_error(frappe.get_traceback(), settings), "Abort stale uploads")
