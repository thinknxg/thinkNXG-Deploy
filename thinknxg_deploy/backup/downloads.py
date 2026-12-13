"""Secure download of backup artifacts.

Offsite: a short-lived signed URL (the browser talks to the bucket directly).
Onsite:  the file is copied from the hosting server to a private folder on the
         Deploy manager, then streamed to the authorised user with a one-time
         token. Nothing is ever exposed through a public URL.
"""

import os
import secrets
import shutil
import time

import frappe
from frappe import _

from thinknxg_deploy.backup import service
from thinknxg_deploy.backup.service import FIELD, FILE_NAMES

TTL_SECONDS = 30 * 60
KEY = "thinknxg_backup_dl::"


def _root() -> str:
	return frappe.get_site_path("private", "backup-downloads")


def filename_for(backup, component: str) -> str:
	return f"{backup.site_url}_{backup.backup_id}_{FILE_NAMES[component]}"


def offsite_url(backup, component: str) -> dict:
	key = backup.get(f"{FIELD[component]}_key")
	if not key:
		frappe.throw(_("This backup has no {0} file.").format(component))
	storage = service.get_storage()
	url = storage.presign_get(key, filename_for(backup, component))
	return {"mode": "url", "url": url, "expires_minutes": storage.cfg.download_link_minutes}


def start_staging(backup, component: str) -> dict:
	if not backup.get(f"{FIELD[component]}_key"):
		frappe.throw(_("This backup has no {0} file.").format(component))
	token = secrets.token_urlsafe(24)
	frappe.cache.set_value(
		KEY + token,
		{
			"status": "Staging",
			"user": frappe.session.user,
			"backup": backup.name,
			"site": backup.site,
			"component": component,
			"filename": filename_for(backup, component),
		},
		expires_in_sec=TTL_SECONDS,
	)
	frappe.enqueue(
		"thinknxg_deploy.backup.downloads.run_stage",
		token=token,
		queue="long",
		timeout=3600,
		enqueue_after_commit=False,
	)
	return {"mode": "staged", "token": token}


def run_stage(token: str):
	state = frappe.cache.get_value(KEY + token)
	if not state:
		return
	backup = frappe.get_doc("Site Backup", state["backup"])
	folder = os.path.join(_root(), token)
	os.makedirs(folder, mode=0o700, exist_ok=True)
	dest = os.path.join(folder, state["filename"])
	try:
		service._ops(
			frappe.get_doc("thinkNXG Site", backup.site),
			{
				"action": "pull",
				"target": "onsite",
				"backup_id": backup.backup_id,
				"artifact_file": FILE_NAMES[state["component"]],
				"manager_dest": dest,
			},
			timeout=3600,
		)
		state.update(status="Ready", path=dest)
	except Exception as exc:
		shutil.rmtree(folder, ignore_errors=True)
		state.update(status="Failed", error=service.clean_error(exc))
	frappe.cache.set_value(KEY + token, state, expires_in_sec=TTL_SECONDS)


def get_state(token: str) -> dict:
	state = frappe.cache.get_value(KEY + token)
	if not state:
		frappe.throw(_("This download link has expired."), frappe.DoesNotExistError)
	return state


def stream(token: str):
	"""Return a streamed response for a staged file, for the user who requested it."""
	from werkzeug.utils import send_file

	state = get_state(token)
	if state.get("user") != frappe.session.user:
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	frappe.has_permission("thinkNXG Site", "read", state["site"], throw=True)
	if state.get("status") != "Ready" or not os.path.isfile(state.get("path", "")):
		frappe.throw(_("The download is not ready."))
	service.audit("Download", state["site"], state["backup"], state["component"])
	frappe.db.commit()
	return send_file(
		state["path"],
		as_attachment=True,
		download_name=state["filename"],
		mimetype="application/gzip",
		max_age=0,
	)


def cleanup_expired():
	root = _root()
	if not os.path.isdir(root):
		return
	cutoff = time.time() - TTL_SECONDS
	for name in os.listdir(root):
		path = os.path.join(root, name)
		if os.path.isdir(path) and os.path.getmtime(path) < cutoff:
			shutil.rmtree(path, ignore_errors=True)
