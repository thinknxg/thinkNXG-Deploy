# Copyright (c) 2026, thinkNXG Technologies and contributors
# For license information, please see license.txt

"""Tracked deployments: stages, checkpoints, pause/resume, redeploy.

A *Deployment Run* is one attempt to deploy a site. It extends the existing deploy workflow
(prepare_repo.yml, render_pwd.yml, compose_up.yml, then the create-site container) with a recorded
state per stage, so a failure pauses the run at the right place and the work already done is kept.

Rules the runner follows:
* a stage is marked Completed only after its step reported success;
* a resumed run first asks the server what really exists (deploy_verify.yml) and re-runs a completed
  stage whose result is gone;
* apps are installed through install_missing_apps.yml, which reads what is installed first, so nothing is
  installed twice;
* at most one run per site executes at a time (row lock + heartbeat + job id).
"""

from __future__ import annotations

import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_to_date, get_datetime, now_datetime, time_diff_in_seconds

from thinknxg_deploy.stack import deployrun as dr
from thinknxg_deploy.stack.redact import redact
from thinknxg_deploy.utils.ansible_runner import extract_marker, failure_message, run_playbook

READY = "Ready to deploy"
STALE_AFTER_MINUTES = 45  # longer than the longest single step (compose up: 30 min)
LOG_LIMIT = 20000


def _marker(result: dict, name: str) -> dict:
	"""The last JSON object a playbook printed under this marker ({} when there is none)."""
	for payload in reversed(extract_marker(result, name) or []):
		if isinstance(payload, dict):
			return payload
	return {}


class StageError(Exception):
	def __init__(self, message: str, *, log: str = "", app: str | None = None, conflicts=None):
		super().__init__(message)
		self.log = log
		self.app = app
		self.conflicts = conflicts


class DeploymentRun(Document):
	def stage_row(self, key: str):
		for row in self.stages:
			if row.stage_key == key:
				return row
		return None

	def states(self) -> dict[str, str]:
		return {row.stage_key: row.status for row in self.stages}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _now():
	return now_datetime()


def _ctl_key(run: str) -> str:
	return f"thinknxg_deploy_run_ctl::{run}"


def _job_id(run: str) -> str:
	return f"thinknxg_deploy_run::{run}"


def _config_snapshot(site) -> dict:
	"""What this deployment is built from. Never contains passwords."""
	return {
		"server": site.server_name,
		"bench_name": site.bench_name,
		"site_url": site.site_url,
		"docker_image": site.get_docker_image(),
		"framework_app": site.framework_app,
		"frappe_version": site.frappe_version,
		"apps": [{"app": row.app_name, "ref": getattr(row, "ref", None)} for row in site.install_apps],
		"resource_profile": site.get("resource_profile") or "Standard",
		"ssl_enabled": int(site.ssl_enabled or 0),
	}


def _is_job_alive(run: str) -> bool:
	try:
		from frappe.utils.background_jobs import is_job_enqueued

		return bool(is_job_enqueued(_job_id(run)))
	except Exception:
		return False


def _is_active(row: dict) -> bool:
	if row["status"] in ("Running", "Retrying"):
		return True
	return row["status"] == "Queued" and (row.get("recovery_status") or "") != READY


def mark_stale_runs(site: str | None = None, *, minutes: int = STALE_AFTER_MINUTES) -> list[str]:
	"""A run that says Running but has no live job and has been silent for a long time was cut off
	(worker restart, server restart). It is marked Interrupted, so it can be resumed."""
	filters = {"status": ["in", ["Running", "Retrying", "Queued"]]}
	if site:
		filters["site"] = site
	changed = []
	cutoff = add_to_date(_now(), minutes=-minutes)
	for row in frappe.get_all(
		"Deployment Run",
		filters=filters,
		fields=["name", "status", "recovery_status", "heartbeat_at", "modified"],
	):
		if row.status == "Queued" and row.recovery_status == READY:
			continue
		beat = get_datetime(row.heartbeat_at or row.modified)
		if beat > cutoff or _is_job_alive(row.name):
			continue
		run = frappe.get_doc("Deployment Run", row.name)
		for st in run.stages:
			if st.status in ("Running", "Retrying"):
				st.status = "Interrupted"
				st.error = "The process stopped before this step finished."
		run.status = "Interrupted"
		run.recovery_status = "Can be resumed"
		run.flags.ignore_permissions = True
		run.save()
		frappe.db.commit()
		changed.append(run.name)
	return changed


def mark_stale_runs_job():
	mark_stale_runs()


def _new_stage_rows(run, states: dict[str, str] | None = None):
	for i, (key, label, desc) in enumerate(dr.STAGES, start=1):
		run.append(
			"stages",
			{
				"stage_key": key,
				"label": label,
				"description": desc,
				"sequence": i,
				"status": (states or {}).get(key, "Pending"),
			},
		)


def start_run(site_name: str, mode: str = "Initial") -> DeploymentRun:
	"""Create the next run for a site. Only one run may be active (checked under a row lock)."""
	if mode not in dr.MODES:
		frappe.throw(_("Unknown deployment mode."))
	frappe.db.get_value("thinkNXG Site", site_name, "name", for_update=True)  # serialise concurrent starts
	mark_stale_runs(site_name)
	rows = frappe.get_all(
		"Deployment Run",
		filters={"site": site_name},
		fields=["name", "status", "recovery_status", "attempt"],
		order_by="creation desc",
	)
	for row in rows:
		if _is_active(row):
			frappe.throw(_("A deployment is already running for this site ({0}).").format(row.name))
	for row in rows:  # a prepared run that was never deployed is replaced by this one
		if row.status == "Queued" and row.recovery_status == READY:
			frappe.db.set_value(
				"Deployment Run",
				row.name,
				{"status": "Cancelled", "recovery_status": "Replaced by a newer run"},
			)
	site = frappe.get_doc("thinkNXG Site", site_name)
	run = frappe.new_doc("Deployment Run")
	run.site = site_name
	run.attempt = (max([r.attempt or 0 for r in rows]) if rows else 0) + 1
	run.mode = mode
	run.status = "Queued"
	run.recovery_status = "Queued for execution"
	run.config_snapshot = json.dumps(_config_snapshot(site), indent=1)
	run.heartbeat_at = _now()
	_new_stage_rows(run)
	run.flags.ignore_permissions = True
	run.insert()
	return run


# ---------------------------------------------------------------------------
# recording
# ---------------------------------------------------------------------------


def _beat(run):
	run.heartbeat_at = _now()


def _save(run):
	run.flags.ignore_permissions = True
	run.save()
	frappe.db.commit()


def _append_log(row, text: str, secrets):
	text = redact(text or "", secrets)
	merged = ((row.log or "") + ("\n" if row.log else "") + text).strip()
	row.log = merged[-LOG_LIMIT:]


def _notify(run, site, error: dict, stage_label: str, actions: list[str], secrets):
	"""A notification in the desk bell, a live event for the open page and a note on the site."""
	subject = f"Deployment {run.name} paused: {error.get('title')}"
	body = (
		f"Site {site.name}, step '{stage_label}'"
		+ (f", app {error.get('app')}" if error.get("app") else "")
		+ f".\n{redact(error.get('hint') or '', secrets)}\nAvailable: {', '.join(actions)}."
	)
	users = {run.owner}
	users.update(
		u.parent
		for u in frappe.get_all(
			"Has Role", filters={"role": "System Manager", "parenttype": "User"}, fields=["parent"]
		)
		if u.parent not in ("Administrator", "Guest")
	)
	try:
		frappe.publish_realtime(
			"thinknxg_deploy_run",
			{
				"run": run.name,
				"site": site.name,
				"status": run.status,
				"stage": stage_label,
				"title": error.get("title"),
			},
			after_commit=True,
		)
		for user in users:
			frappe.get_doc(
				{
					"doctype": "Notification Log",
					"subject": subject,
					"email_content": body,
					"for_user": user,
					"type": "Alert",
					"document_type": "Deployment Run",
					"document_name": run.name,
				}
			).insert(ignore_permissions=True)
		site.add_comment("Comment", text=subject)
	except Exception:
		frappe.log_error(redact(frappe.get_traceback(), secrets), "Deployment notification failed")


def _set_site_status(site_name: str, status: str):
	if frappe.db.get_value("thinkNXG Site", site_name, "status") != status:
		frappe.db.set_value("thinkNXG Site", site_name, "status", status, update_modified=False)


# ---------------------------------------------------------------------------
# stage executors. Each returns log text, or raises StageError.
# ---------------------------------------------------------------------------


class Ctx:
	def __init__(self, run, site):
		self.run = run
		self.site = site
		self.secrets = site._secrets()
		self.retry = 0  # how many times the current stage was retried
		self.modules: dict | None = None

	def play(self, playbook: str, extra: dict | None = None, timeout: int = 60 * 15) -> dict:
		extra_vars = {"bench_name": self.site.bench_name, "site_url": self.site.site_url}
		extra_vars.update(extra or {})
		return run_playbook(
			server_name=self.site.server_name,
			playbook_path=playbook,
			extra_vars=extra_vars,
			secrets=self.secrets,
			timeout=timeout,
		)

	def play_ok(self, playbook: str, extra=None, timeout: int = 60 * 15) -> dict:
		result = self.play(playbook, extra, timeout)
		if result.get("status") != "success":
			raise StageError(
				f"{playbook}: {redact(failure_message(result), self.secrets)}",
				log=redact(failure_message(result), self.secrets),
			)
		return result

	def image_modules(self) -> dict | None:
		"""The module names of every app in the site's image (None when it cannot be read)."""
		if self.modules is None:
			try:
				result = self.play(
					"check_image_modules.yml", {"docker_image": self.site.get_docker_image()}, 60 * 5
				)
				marker = _marker(result, "THINKNXG_MODULES") if result.get("status") == "success" else None
				self.modules = marker if isinstance(marker, dict) and marker else {}
			except Exception:
				self.modules = {}
		return self.modules or None

	def conflicts(self) -> list[dict]:
		mods = self.image_modules()
		return dr.module_conflicts(mods) if mods else []

	def probe(self) -> dict:
		result = self.play("deploy_verify.yml", None, 60 * 3)
		if result.get("status") != "success":
			return {}
		return _marker(result, "THINKNXG_VERIFY")


def stage_validate(ctx: Ctx) -> str:
	site = ctx.site
	site.validate_server()
	if site.status in ("Building", "Build Failed"):
		raise StageError(_("The custom image is not built yet."))
	if not site.get_install_order():
		raise StageError(_("The site has no apps selected."))
	lines = [f"Server {site.server_name} is prepared.", f"Image {site.get_docker_image()}."]
	conflicts = ctx.conflicts()
	if conflicts:
		raise StageError(
			dr.explain_module_conflicts(conflicts),
			log="\n".join(lines + [f"Module '{c['module']}': {', '.join(c['apps'])}" for c in conflicts]),
			conflicts=conflicts,
		)
	if ctx.image_modules():
		lines.append(f"Module names checked across {len(ctx.modules)} apps: no clashes.")
	else:
		lines.append("The image could not be scanned for module name clashes; continuing.")
	return "\n".join(lines)


def stage_prepare(ctx: Ctx) -> str:
	ctx.play_ok("prepare_repo.yml")
	return "Site folder prepared."


def stage_render(ctx: Ctx) -> str:
	ctx.play_ok("render_pwd.yml", ctx.site.get_deployment_vars())
	return "pwd.yml generated."


def stage_start(ctx: Ctx) -> str:
	ctx.play_ok("compose_up.yml", None, 60 * 30)
	return "Services started."


def _install_error(ctx: Ctx, log: str, *, default_app: str | None = None) -> StageError:
	parsed = dr.parse_install_log(log)
	app = parsed["app"] or default_app
	conflicts = (
		ctx.conflicts() if ("module import failed" in log.lower() or "no module named" in log.lower()) else []
	)
	detail = parsed["error"] or "The site could not be created."
	return StageError(detail, log=log, app=app, conflicts=conflicts)


def stage_install(ctx: Ctx) -> str:
	site = ctx.site
	wanted = ",".join(site.get_install_order())
	if ctx.retry:
		# A retry never repeats what worked: finish the apps still missing, or recreate the site
		# container when the site was never created.
		probe = ctx.probe()
		if probe.get("site_dir"):
			result = ctx.play("install_missing_apps.yml", {"apps_csv": wanted}, 60 * 40)
			marker = _marker(result, "THINKNXG_APPS")
			if not marker.get("ok", result.get("status") == "success"):
				raise _install_error(
					ctx, marker.get("log") or failure_message(result), default_app=marker.get("failed")
				)
			done = marker.get("installed_now") or []
			return "Installed now: " + (", ".join(done) if done else "none (all apps were already installed)")
		ctx.play_ok("restart_create_site.yml", None, 60 * 5)
	result = ctx.play_ok("install_apps_status.yml", {"wait_seconds": 900}, 60 * 18)
	marker = _marker(result, "THINKNXG_INSTALL")
	log = marker.get("log") or ""
	state, code = marker.get("state"), marker.get("exit_code", -1)
	if state in ("created", "running", "restarting"):
		raise StageError("The site creation is still running after 15 minutes.", log=log)
	if state == "missing":
		raise StageError("The site creation container was not found on the server.", log=log)
	if code != 0:
		raise _install_error(ctx, log)
	# The container reports success also when the site already existed, so confirm the apps.
	result = ctx.play("install_missing_apps.yml", {"apps_csv": wanted}, 60 * 40)
	marker = _marker(result, "THINKNXG_APPS")
	if not marker.get("ok", result.get("status") == "success"):
		raise _install_error(
			ctx, marker.get("log") or failure_message(result), default_app=marker.get("failed")
		)
	done = marker.get("installed_now") or []
	return "Site created. " + (
		f"Installed after creation: {', '.join(done)}" if done else "All apps are installed."
	)


REQUIRED_SERVICES = {
	"backend",
	"db",
	"redis-cache",
	"redis-queue",
	"scheduler",
	"queue-short",
	"queue-long",
	"websocket",
}


def stage_health(ctx: Ctx) -> str:
	probe = ctx.probe()
	if not probe:
		raise StageError("The server could not be checked.")
	running = set(probe.get("services_running") or [])
	missing = sorted(REQUIRED_SERVICES - running)
	if missing:
		raise StageError(
			f"Services not running: {', '.join(missing)}.", log=f"Running: {', '.join(sorted(running))}"
		)
	not_installed = [a for a in ctx.site.get_install_order() if a not in (probe.get("installed_apps") or [])]
	if not_installed:
		raise StageError(
			f"Apps not installed: {', '.join(not_installed)}.",
			app=not_installed[0],
			log="Installed: " + ", ".join(probe.get("installed_apps") or []),
		)
	return f"{len(running)} services running; {len(probe.get('installed_apps') or [])} apps installed."


def stage_finish(ctx: Ctx) -> str:
	site = ctx.site
	site.reload()
	site.status = "Deployed"
	site.last_deployed_at = _now()
	site.save()
	site._submit_when_deployed()
	frappe.enqueue_doc(
		"thinkNXG Site", site.name, "refresh_installed_versions", queue="long", enqueue_after_commit=True
	)
	return "The site is deployed."


EXECUTORS = {
	"validate": stage_validate,
	"prepare": stage_prepare,
	"render": stage_render,
	"start": stage_start,
	"install": stage_install,
	"health": stage_health,
	"finish": stage_finish,
}


# ---------------------------------------------------------------------------
# the runner
# ---------------------------------------------------------------------------


def _requested(run_name: str) -> str | None:
	return frappe.cache().get_value(_ctl_key(run_name))


def _clear_request(run_name: str):
	frappe.cache().delete_value(_ctl_key(run_name))


def _plan_resume(ctx: Ctx, run) -> list[str]:
	"""Validate what a resumed run recorded as done before skipping it."""
	notes: list[str] = []
	states = run.states()
	try:
		current = _config_snapshot(ctx.site)
		before = json.loads(run.config_snapshot or "{}")
		changed = [k for k in current if k in before and before[k] != current[k]]
		if changed:
			notes.append(
				f"The configuration changed since this run started ({', '.join(changed)}); "
				"validation and the compose file are done again."
			)
			states["validate"] = "Pending"
			for key in dr.STAGE_KEYS[dr.STAGE_KEYS.index("render") :]:
				states[key] = "Pending"
			run.config_snapshot = json.dumps(current, indent=1)
	except (ValueError, TypeError):
		pass
	if any(v == "Completed" for v in states.values()):
		probe = ctx.probe()
		if probe:
			states, more = dr.plan_resume(states, probe)
			notes.extend(more)
	for row in run.stages:
		if row.status == "Completed" and states.get(row.stage_key) != "Completed":
			row.status = "Pending"
			row.completed_at = None
	return notes


def execute_run(run_name: str, user: str | None = None, until: str | None = None) -> dict:
	"""Run (or continue) a deployment. Safe to call again for a paused or interrupted run."""
	run = frappe.get_doc("Deployment Run", run_name)
	if run.status in ("Completed", "Cancelled"):
		return {"status": 200, "message": _("This deployment is already {0}.").format(run.status.lower())}
	site = frappe.get_doc("thinkNXG Site", run.site)
	ctx = Ctx(run, site)
	resuming = (
		any(r.status in ("Failed", "Paused", "Interrupted", "Running", "Retrying") for r in run.stages)
		or run.mode == "Resume"
	)

	run.status = "Retrying" if resuming else "Running"
	run.started_at = run.started_at or _now()
	run.recovery_status = "Resuming" if resuming else "In progress"
	run.error_title = run.error_app = run.error_stage = run.suggestion = run.error_detail = None
	run.failed_at = None
	_beat(run)
	_save(run)
	_set_site_status(run.site, "Deploying")
	frappe.db.commit()

	if resuming:
		notes = _plan_resume(ctx, run)
		if notes:
			_append_log(
				run.stage_row(dr.first_open_stage(run.states()) or "finish"), "\n".join(notes), ctx.secrets
			)
		_save(run)

	for key in dr.STAGE_KEYS:
		row = run.stage_row(key)
		if row.status == "Completed":
			continue
		ask = _requested(run.name)
		if ask in ("pause", "cancel"):
			return _stop_on_request(run, site, ask, ctx.secrets)

		retried = row.status in ("Failed", "Paused", "Interrupted", "Retrying")
		ctx.retry = (row.retry_count or 0) + 1 if retried else 0
		if retried:
			row.retry_count = ctx.retry
		row.status = "Retrying" if retried else "Running"
		row.started_at = _now()
		row.completed_at = None
		row.error = None
		run.current_stage = key
		_beat(run)
		_save(run)
		started = row.started_at
		try:
			log = EXECUTORS[key](ctx)
		except Exception as exc:
			return _pause_on_error(run, site, key, exc, ctx)
		row = run.stage_row(key)
		row.status = "Completed"
		row.completed_at = _now()
		row.duration = round(time_diff_in_seconds(row.completed_at, started), 1)
		_append_log(row, log, ctx.secrets)
		run.last_successful_stage = key
		_beat(run)
		_save(run)
		if until and key == until:
			run.status = "Queued"
			run.recovery_status = READY
			run.current_stage = None
			_save(run)
			_set_site_status(run.site, "Ready To Deploy")
			frappe.db.set_value("thinkNXG Site", run.site, "last_deployed_at", _now(), update_modified=False)
			frappe.db.commit()
			return {"status": 200, "message": _("Deployment prepared successfully"), "run": run.name}

	_clear_request(run.name)
	run.status = "Completed"
	run.completed_at = _now()
	run.current_stage = None
	run.recovery_status = "Not needed"
	_save(run)
	return {"status": 200, "message": _("Deployment completed successfully"), "run": run.name}


def _pause_on_error(run, site, key: str, exc: Exception, ctx: Ctx) -> dict:
	secrets = ctx.secrets
	frappe.db.rollback()
	run.reload()
	_clear_request(run.name)
	row = run.stage_row(key)
	label = dr.stage_info(key)[0]
	if isinstance(exc, StageError):
		raw, log, app, conflicts = str(exc), exc.log, exc.app, exc.conflicts
	else:
		raw, log, app, conflicts = frappe.utils.cstr(exc), frappe.get_traceback(), None, None
		frappe.log_error(redact(log, secrets), f"Deployment {run.name} failed at {label}")
	raw, log = redact(raw, secrets), redact(log or "", secrets)
	error = dr.classify_error(raw + "\n" + log, conflicts=conflicts, app=app)
	row.status = "Failed"
	row.completed_at = _now()
	row.error = (error["title"] + ": " + raw)[:1000]
	_append_log(row, log or raw, secrets)
	run.status = "Paused" if error["recoverable"] else "Failed"
	run.current_stage = key
	run.failed_at = _now()
	run.error_title = error["title"]
	run.error_app = error.get("app")
	run.error_stage = label
	run.recoverable = 1 if error["recoverable"] else 0
	run.suggestion = error["hint"]
	run.error_detail = (raw + ("\n\n" + log if log and log != raw else ""))[-LOG_LIMIT:]
	run.recovery_status = (
		"Waiting for you: retry, resume, or redeploy"
		if error["recoverable"]
		else "Needs a change before it can continue"
	)
	_beat(run)
	_save(run)
	_set_site_status(run.site, "Failed")
	actions = dr.recovery_actions(error, run.status)
	_notify(run, site, error, label, actions, secrets)
	frappe.db.commit()
	return {"status": 500, "message": error["title"] + ": " + raw, "run": run.name}


def _stop_on_request(run, site, ask: str, secrets) -> dict:
	run.reload()
	if ask == "cancel":
		for row in run.stages:
			if row.status in ("Pending", "Running", "Retrying", "Paused", "Interrupted", "Failed"):
				row.status = "Cancelled"
		run.status = "Cancelled"
		run.recovery_status = "Cancelled by a user"
		_clear_request(run.name)
		prepared = run.stage_row("render") is not None and run.stage_row("render").status == "Completed"
		_set_site_status(
			run.site,
			"Ready To Deploy" if prepared and not run.stage_row("start").status == "Completed" else "Failed",
		)
	else:
		run.status = "Paused"
		run.recovery_status = "Paused by a user"
		_clear_request(run.name)
		_set_site_status(run.site, "Failed")
	_beat(run)
	_save(run)
	frappe.db.commit()
	return {"status": 200, "message": _("Deployment {0}.").format(run.status.lower()), "run": run.name}


# ---------------------------------------------------------------------------
# actions used by the API and the site
# ---------------------------------------------------------------------------


def _enqueue(run_name: str):
	user = frappe.session.user
	frappe.enqueue(
		"thinknxg_deploy.thinknxg_deploy.doctype.deployment_run.deployment_run.execute_run",
		run_name=run_name,
		user=user,
		queue="long",
		timeout=60 * 120,
		job_id=_job_id(run_name),
		deduplicate=True,
		enqueue_after_commit=True,
	)


def _guard(run_name: str, allowed: tuple[str, ...]):
	run = frappe.get_doc("Deployment Run", run_name)
	frappe.has_permission("thinkNXG Site", "write", doc=run.site, throw=True)
	frappe.db.get_value("thinkNXG Site", run.site, "name", for_update=True)
	mark_stale_runs(run.site)
	run.reload()
	if run.status not in allowed:
		frappe.throw(
			_("This deployment is {0}; this action needs it to be {1}.").format(
				run.status, " or ".join(allowed)
			)
		)
	return run


def deploy_prepared(site_name: str) -> dict:
	"""Deploy a site that was prepared (or never tracked): continue its prepared run, or start a new one."""
	frappe.db.get_value("thinkNXG Site", site_name, "name", for_update=True)
	mark_stale_runs(site_name)
	prepared = frappe.db.get_value(
		"Deployment Run",
		{"site": site_name, "status": "Queued", "recovery_status": READY},
		"name",
		order_by="creation desc",
	)
	if prepared:
		run = frappe.get_doc("Deployment Run", prepared)
		run.recovery_status = "Queued for execution"
		_beat(run)
		_save(run)
	else:
		run = start_run(site_name, "Initial")
		_save(run)
	_enqueue(run.name)
	return {
		"status": 200,
		"message": _("Deployment started. Follow it in the deployment timeline."),
		"run": run.name,
	}


def resume(run_name: str) -> dict:
	"""Continue from the last valid checkpoint: only pending or failed stages run."""
	run = _guard(run_name, dr.RESUMABLE_RUN)
	_clear_request(run.name)
	run.mode = "Resume"
	run.status = "Queued"
	run.recovery_status = "Queued for execution"
	_beat(run)
	_save(run)
	_enqueue(run.name)
	return {"status": 200, "message": _("Resuming deployment {0}.").format(run.name), "run": run.name}


def retry_failed_stage(run_name: str) -> dict:
	"""Retry the stage that failed (the same as resume, but refused when a retry cannot help)."""
	run = _guard(run_name, dr.RESUMABLE_RUN)
	if run.status == "Failed" and not run.recoverable:
		frappe.throw(_("Retrying cannot fix this: {0}").format(run.suggestion or run.error_title))
	return resume(run_name)


def request_pause(run_name: str) -> dict:
	run = _guard(run_name, dr.ACTIVE_RUN)
	frappe.cache().set_value(_ctl_key(run.name), "pause", expires_in_sec=60 * 60 * 3)
	return {
		"status": 200,
		"message": _("The deployment will pause after the current step finishes."),
		"run": run.name,
	}


def request_cancel(run_name: str) -> dict:
	run = _guard(run_name, dr.ACTIVE_RUN + dr.RESUMABLE_RUN + ("Queued",))
	if run.status in dr.ACTIVE_RUN and run.recovery_status != READY:
		frappe.cache().set_value(_ctl_key(run.name), "cancel", expires_in_sec=60 * 60 * 3)
		return {
			"status": 200,
			"message": _("The deployment will be cancelled after the current step finishes."),
			"run": run.name,
		}
	return _stop_on_request(run, frappe.get_doc("thinkNXG Site", run.site), "cancel", [])


def redeploy(site_name: str, mode: str = "Resume", source_run: str | None = None) -> dict:
	"""Option A (Resume): continue the latest unfinished run. Option B (Fresh): a new run from the beginning."""
	frappe.has_permission("thinkNXG Site", "write", doc=site_name, throw=True)
	if mode == "Resume":
		run_name = source_run or frappe.db.get_value(
			"Deployment Run",
			{"site": site_name, "status": ["in", list(dr.RESUMABLE_RUN)]},
			"name",
			order_by="creation desc",
		)
		if not run_name:
			frappe.throw(
				_("There is no unfinished deployment to resume. Start a fresh redeployment instead.")
			)
		return resume(run_name)
	if mode != "Fresh":
		frappe.throw(_("Unknown redeploy mode."))
	if frappe.db.get_value("thinkNXG Site", site_name, "status") == "Deployed" and not frappe.db.exists(
		"Deployment Run", {"site": site_name, "status": ["in", list(dr.RESUMABLE_RUN)]}
	):
		frappe.throw(_("The site is deployed and no deployment needs recovery."))
	run = start_run(site_name, "Fresh")
	_save(run)
	_enqueue(run.name)
	return {"status": 200, "message": _("Fresh redeployment {0} started.").format(run.name), "run": run.name}


def timeline(run_name: str) -> dict:
	"""Everything the timeline page shows for one run."""
	run = frappe.get_doc("Deployment Run", run_name)
	frappe.has_permission("thinkNXG Site", "read", doc=run.site, throw=True)
	if run.status in ("Running", "Retrying", "Queued"):
		mark_stale_runs(run.site)
		run.reload()
	stages = []
	for row in run.stages:
		duration = row.duration
		if row.status in ("Running", "Retrying") and row.started_at:
			duration = round(time_diff_in_seconds(_now(), row.started_at), 1)
		stages.append(
			{
				"key": row.stage_key,
				"label": row.label,
				"description": row.description,
				"status": row.status,
				"started_at": row.started_at,
				"completed_at": row.completed_at,
				"duration": duration,
				"retry_count": row.retry_count or 0,
				"error": row.error,
				"log": row.log,
			}
		)
	error = {"recoverable": bool(run.recoverable)}
	actions = dr.recovery_actions(error, run.status) if run.recovery_status != READY else []
	return {
		"name": run.name,
		"site": run.site,
		"attempt": run.attempt,
		"mode": run.mode,
		"status": run.status,
		"current_stage": run.current_stage,
		"last_successful_stage": run.last_successful_stage,
		"recovery_status": run.recovery_status,
		"started_at": run.started_at,
		"completed_at": run.completed_at,
		"error": {
			"title": run.error_title,
			"app": run.error_app,
			"stage": run.error_stage,
			"failed_at": run.failed_at,
			"suggestion": run.suggestion,
			"detail": run.error_detail,
			"recoverable": bool(run.recoverable),
		}
		if run.error_title
		else None,
		"actions": actions,
		"stages": stages,
	}


def history(site_name: str) -> list[dict]:
	frappe.has_permission("thinkNXG Site", "read", doc=site_name, throw=True)
	mark_stale_runs(site_name)
	return frappe.get_all(
		"Deployment Run",
		filters={"site": site_name},
		fields=[
			"name",
			"attempt",
			"mode",
			"status",
			"current_stage",
			"last_successful_stage",
			"recovery_status",
			"started_at",
			"completed_at",
			"error_title",
			"creation",
		],
		order_by="creation desc",
		limit=50,
	)
