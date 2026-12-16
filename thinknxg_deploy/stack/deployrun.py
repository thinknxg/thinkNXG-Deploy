"""Deployment lifecycle logic that needs no Frappe: stages, states, error analysis, resume planning.

The stages below are the steps the deploy workflow really performs (prepare_repo.yml, render_pwd.yml,
compose_up.yml, then the ``create-site`` container that creates the site and installs each app). Nothing
here marks a stage as done: the runner does that only after the step reported success.
"""

from __future__ import annotations

import re
from collections import defaultdict

# key, label, description
STAGES: list[tuple[str, str, str]] = [
	(
		"validate",
		"Configuration validation",
		"Server, image and app list are checked, and the image is scanned for module name clashes.",
	),
	("prepare", "Server preparation", "The site folder and compose files are prepared on the server."),
	("render", "Compose configuration", "The stack configuration (pwd.yml) is generated for this site."),
	("start", "Start services", "Database, cache, queues and the web services are started."),
	(
		"install",
		"Site creation and app installation",
		"The site is created and every selected app is installed.",
	),
	("health", "Final health checks", "The web, worker and scheduler services are confirmed running."),
	("finish", "Deployment completed", "The site is marked deployed and installed versions are read."),
]
STAGE_KEYS = [s[0] for s in STAGES]

STAGE_STATUSES = (
	"Pending",
	"Running",
	"Completed",
	"Failed",
	"Paused",
	"Interrupted",
	"Retrying",
	"Cancelled",
)
RUN_STATUSES = ("Queued", "Running", "Completed", "Failed", "Paused", "Interrupted", "Retrying", "Cancelled")
ACTIVE_RUN = ("Queued", "Running", "Retrying")
RESUMABLE_RUN = ("Failed", "Paused", "Interrupted")
MODES = ("Initial", "Resume", "Fresh")


def stage_info(key: str) -> tuple[str, str]:
	for k, label, desc in STAGES:
		if k == key:
			return label, desc
	return key, ""


def first_open_stage(states: dict[str, str]) -> str | None:
	"""The first stage that is not Completed (the checkpoint to continue from)."""
	for key in STAGE_KEYS:
		if states.get(key) != "Completed":
			return key
	return None


def last_completed_stage(states: dict[str, str]) -> str | None:
	last = None
	for key in STAGE_KEYS:
		if states.get(key) == "Completed":
			last = key
		else:
			break
	return last


# ---------------------------------------------------------------------------
# Resume planning: validate what was completed before skipping it
# ---------------------------------------------------------------------------


def plan_resume(states: dict[str, str], probe: dict) -> tuple[dict[str, str], list[str]]:
	"""Decide which completed stages are still valid.

	``probe`` is what the server reports (``deploy_verify.yml``): ``repo_dir``, ``pwd_file``, ``services_running``
	(list), ``site_dir`` and ``installed_apps`` (list). A completed stage whose result is gone is reset to
	Pending, together with every later stage, so nothing is skipped on trust.
	Returns (new_states, notes).
	"""
	new = dict(states)
	notes: list[str] = []
	reset_from: str | None = None

	def reset(stage: str, why: str):
		nonlocal reset_from
		if reset_from is None or STAGE_KEYS.index(stage) < STAGE_KEYS.index(reset_from):
			reset_from = stage
			notes.append(f"{stage_info(stage)[0]} will run again: {why}")

	if new.get("prepare") == "Completed" and not probe.get("repo_dir"):
		reset("prepare", "the site folder is missing on the server")
	if new.get("render") == "Completed" and not probe.get("pwd_file"):
		reset("render", "the compose file is missing on the server")
	if new.get("start") == "Completed" and not {"backend", "db"} <= set(probe.get("services_running") or []):
		reset("start", "the services are not running")
	if new.get("install") == "Completed" and not probe.get("site_dir"):
		reset("install", "the site folder was not found")
	if reset_from:
		for key in STAGE_KEYS[STAGE_KEYS.index(reset_from) :]:
			new[key] = "Pending"
	return new, notes


# ---------------------------------------------------------------------------
# Error analysis
# ---------------------------------------------------------------------------

_INSTALLING = re.compile(r"^Installing (?!frappe\.\.\.)([A-Za-z0-9_]+)(?:\.\.\.)?\s*$", re.M)
_ERR_LINE = re.compile(
	r"^(?:\w+Error|ImportError|ModuleNotFoundError|Exception|Error)\b.*$|^(?:An error occurred while installing).*$",
	re.M,
)


def parse_install_log(log: str) -> dict:
	"""From the create-site container log: the app being installed when it stopped, and the error line."""
	log = log or ""
	apps = _INSTALLING.findall(log)
	errors = [m.group(0).strip() for m in _ERR_LINE.finditer(log)]
	# the last "Error: ..." / "...Error: ..." line is the root cause
	return {
		"app": apps[-1] if apps else None,
		"error": errors[-1] if errors else None,
		"installed_seen": apps,
	}


def module_conflicts(modules_by_app: dict[str, list[str]]) -> list[dict]:
	"""Module names declared by more than one app. Frappe maps a module to one app, so a clash makes
	one app load the other's DocTypes from the wrong package."""
	owners: dict[str, list[str]] = defaultdict(list)
	for app, modules in modules_by_app.items():
		for module in set(m.strip() for m in modules or [] if m and m.strip()):
			owners[module].append(app)
	return [
		{"module": module, "apps": sorted(apps)} for module, apps in sorted(owners.items()) if len(apps) > 1
	]


def explain_module_conflicts(conflicts: list[dict]) -> str:
	parts = [f"'{c['module']}' is declared by {' and '.join(c['apps'])}" for c in conflicts]
	return (
		"Two apps use the same module name: "
		+ "; ".join(parts)
		+ ". Only one app can own a module name, so installing one of them looks for its DocTypes in the other app. "
		"Rename the module in the app that does not own it (its modules.txt, the module folder, and every DocType's module), "
		"then rebuild the image."
	)


def classify_error(text: str, *, conflicts: list[dict] | None = None, app: str | None = None) -> dict:
	"""Turn a raw failure into a title, the likely cause and what to do. Always returns something usable."""
	raw = text or ""
	low = raw.lower()
	out = {
		"title": "The deployment step failed",
		"hint": "Open the details and check the log.",
		"recoverable": True,
		"app": app,
	}

	if conflicts:
		out.update(
			title="Module name clash between apps",
			hint=explain_module_conflicts(conflicts),
			recoverable=False,  # retrying cannot help; the app has to change
		)
	elif ("no module named" in low and "doctype" in low) or "module import failed" in low:
		out.update(
			title="An app's DocType module could not be imported",
			hint="The app declares a module whose Python package is missing or belongs to another app. Check the app's modules.txt and folder names, then rebuild the image.",
			recoverable=False,
		)
	elif (
		"no matching distribution" in low
		or "could not find a version" in low
		or "dependency conflict" in low
		or "conflicting dependencies" in low
	):
		out.update(
			title="Dependency conflict",
			hint="Two apps require incompatible package versions. Align the versions in the app requirements, then rebuild the image.",
			recoverable=False,
		)
	elif (
		"can't connect to mysql" in low
		or "can't connect to server on" in low
		or ("wait-for-it" in low and "timeout" in low)
	):
		out.update(
			title="The database was not reachable",
			hint="The database service was still starting or is unhealthy. Retry in a minute; if it repeats, check the db container on the server.",
		)
	elif "no space left on device" in low:
		out.update(
			title="The server is out of disk space",
			hint="Free disk space (Servers > Resources > Free up disk space), then retry.",
		)
	elif "timed out" in low or "timeout" in low:
		out.update(
			title="The step timed out",
			hint="The server may be busy. Retry; if it repeats, check server load.",
		)
	elif "permission denied" in low:
		out.update(
			title="Permission denied on the server",
			hint="Check the SSH user's rights on the server, then retry.",
		)
	elif "docker" in low and ("cannot connect" in low or "is the docker daemon running" in low):
		out.update(
			title="Docker is not running on the server", hint="Start Docker on the server, then retry."
		)
	return out


def build_notification(
	run_name: str, site: str, stage_label: str, error: dict, failed_at: str, actions: list[str]
) -> dict:
	"""The content of the error notification (no secrets: callers redact before storing)."""
	return {
		"deployment": run_name,
		"site": site,
		"stage": stage_label,
		"app": error.get("app"),
		"title": error.get("title"),
		"suggestion": error.get("hint"),
		"failed_at": failed_at,
		"actions": actions,
	}


def recovery_actions(error: dict, status: str) -> list[str]:
	"""Which buttons make sense for a stopped run."""
	if status in ACTIVE_RUN:
		return ["Pause", "Cancel"]
	if status in RESUMABLE_RUN:
		actions = ["Resume", "Fresh redeploy", "Cancel"]
		if error and error.get("recoverable", True):
			actions.insert(0, "Retry")
		return actions
	return []
