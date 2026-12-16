# Copyright (c) 2025, Venkatesh M and contributors
# For license information, please see license.txt

import os
import subprocess

import frappe
from frappe import _
from frappe.model.document import Document

from thinknxg_deploy.utils.ansible_runner import run_playbook


class Server(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		compose_installed: DF.Check
		compose_version: DF.Data | None
		docker_installed: DF.Check
		docker_version: DF.Data | None
		last_prepared_at: DF.Datetime | None
		last_verified_at: DF.Datetime | None
		server_ip: DF.Data
		server_name: DF.Data
		ssh_port: DF.Int
		ssh_user: DF.Data
		traefik_deployed: DF.Check
		traefik_domain: DF.Data
		traefik_email: DF.Data
		traefik_password: DF.Password
		traefik_username: DF.Data
		traefik_version: DF.Data | None
		verify_status: DF.Literal[
			"Not Verified", "Verifying", "Verified", "Failed", "Not Prepared", "Preparing", "Prepared"
		]
	# end: auto-generated types

	def validate(self):
		if not self.traefik_email:
			self.traefik_email = frappe.session.user
		self.created_by = frappe.session.user
		self.server_name = " ".join((self.server_name or "").split())
		if not self.server_name:
			self.server_name = self.server_ip or self.name
		if frappe.db.exists("Server", {"server_name": self.server_name, "name": ["!=", self.name]}):
			frappe.throw(
				_("Another server is already named {0}. Pick a different name.").format(self.server_name)
			)

	@staticmethod
	def _read_local_public_key() -> str | None:
		"""Attempt to read a usable SSH public key from standard locations.

		Returns the first available public key content, or None.
		"""
		candidate_paths = [
			os.path.expanduser(path)
			for path in [
				"~/.ssh/id_ed25519.pub",
				"~/.ssh/id_rsa.pub",
				"~/.ssh/id_ecdsa.pub",
				"~/.ssh/id_dsa.pub",
			]
		]
		for candidate in candidate_paths:
			try:
				if os.path.exists(candidate):
					with open(candidate) as fh:
						data = fh.read().strip()
						if data:
							return data
			except Exception:
				continue
		private_candidates = [
			os.path.expanduser(p)
			for p in [
				"~/.ssh/id_ed25519",
				"~/.ssh/id_rsa",
				"~/.ssh/id_ecdsa",
				"~/.ssh/id_dsa",
			]
		]
		for private_key in private_candidates:
			try:
				if os.path.exists(private_key):
					result = subprocess.run(
						["ssh-keygen", "-y", "-f", private_key],
						stdout=subprocess.PIPE,
						stderr=subprocess.DEVNULL,
						text=True,
						check=False,
					)
					pub = (result.stdout or "").strip()
					if pub:
						return pub
			except Exception:
				continue
		return None

	def prepare_server(self, include_traefik=False):
		"""
		Unified server preparation that installs Docker, Docker Compose, and optionally Traefik.
		Checks if components are already installed before attempting installation.

		Args:
			include_traefik: Whether to also deploy Traefik (default: False, requires traefik fields to be set)
		"""
		if include_traefik:
			if self.docker_installed and self.compose_installed and self.traefik_deployed:
				return {
					"status": 200,
					"message": "Server is already prepared with Docker, Docker Compose, and Traefik",
					"docker_version": self.docker_version or "Unknown",
					"compose_version": self.compose_version or "Unknown",
					"traefik_version": self.traefik_version or "Unknown",
					"skipped": True,
				}
		else:
			if self.docker_installed and self.compose_installed:
				return {
					"status": 200,
					"message": "Server is already prepared with Docker and Docker Compose",
					"docker_version": self.docker_version or "Unknown",
					"compose_version": self.compose_version or "Unknown",
					"skipped": True,
				}

		extra_vars = {}

		if include_traefik:
			if not self.traefik_domain:
				frappe.throw(frappe._("Traefik domain is required for Traefik deployment"))
			if not self.traefik_email:
				frappe.throw(frappe._("Traefik email is required for Traefik deployment"))
			if not self.traefik_username:
				frappe.throw(frappe._("Traefik username is required for Traefik deployment"))
			if not self.traefik_password:
				frappe.throw(frappe._("Traefik password is required for Traefik deployment"))

			extra_vars = {
				"traefik_domain": self.traefik_domain,
				"traefik_email": self.traefik_email,
				"traefik_username": self.traefik_username,
				"traefik_password": self.get_password("traefik_password"),
			}

		result = run_playbook(
			host=self.server_ip,
			playbook_path="prepare_server.yml",
			become=True,
			extra_vars=extra_vars if extra_vars else None,
		)

		if not result.get("ok"):
			data = result.get("data", {})
			error_msg = (
				data.get("message") or data.get("stderr_tail") or data.get("stderr") or "Unknown error"
			)

			log_ref = f" (Check log: {result.get('log_id')})" if result.get("log_id") else ""
			frappe.log_error(
				title="Server Preparation Failed",
				message=f"Server: {self.name}\nFull response: {frappe.as_json(result, indent=2)}",
			)

			frappe.throw(f"Failed to prepare server: {error_msg}{log_ref}")

		data = result.get("data", {})

		if data.get("stderr"):
			frappe.log_error(f"Server preparation stderr: {data.get('stderr')}", "Server Preparation Warning")

		docker_version = "Unknown"
		compose_version = "Unknown"
		traefik_version = None

		raw_json = data.get("raw_json", {})
		plays = raw_json.get("plays", [])

		for play in plays:
			tasks = play.get("tasks", [])
			for task in tasks:
				task_info = task.get("task", {})
				task_name = task_info.get("name", "")
				hosts_data = task.get("hosts", {})

				for _host, host_result in hosts_data.items():
					if task_name == "Get Docker version":
						docker_version = host_result.get("stdout", "").strip() or "Unknown"
					elif task_name == "Get Docker Compose version":
						compose_version = host_result.get("stdout", "").strip() or "Unknown"
					elif task_name == "Get Traefik version":
						traefik_version = host_result.get("stdout", "").strip() or "v2.11"

		self.docker_installed = True
		self.docker_version = docker_version
		self.compose_installed = True
		self.compose_version = compose_version
		self.verify_status = "Prepared"
		self.last_prepared_at = frappe.utils.now_datetime()

		if include_traefik and traefik_version:
			self.traefik_deployed = True
			self.traefik_version = traefik_version

		self.save()

		response = {
			"status": 200,
			"message": "Server prepared successfully",
			"log_id": result.get("log_id"),
			"docker_version": docker_version,
			"compose_version": compose_version,
		}

		if include_traefik and traefik_version:
			response["traefik_version"] = traefik_version
			response["traefik_domain"] = self.traefik_domain
			response["message"] = (
				f"Server prepared with Docker {docker_version}, Compose {compose_version}, and Traefik {traefik_version}"
			)
		else:
			response["message"] = (
				f"Server prepared with Docker {docker_version} and Compose {compose_version}"
			)

		return response


@frappe.whitelist(methods=["POST"])
def rename_server(server_name: str, new_name: str) -> dict:
	"""Give a server the name shown everywhere in the app. Its ID and links do not change."""
	doc = frappe.get_doc("Server", server_name)
	doc.check_permission("write")
	new_name = " ".join((new_name or "").split())
	if not new_name:
		frappe.throw(_("Enter a name."))
	if len(new_name) > 140:
		frappe.throw(_("The name can have at most 140 characters."))
	doc.server_name = new_name
	doc.save()
	return {"name": doc.name, "server_name": doc.server_name}


@frappe.whitelist(methods=["POST"])
def set_certificate_email(server_name: str, email: str) -> dict:
	"""Set the Let's Encrypt contact email on the server's Traefik and keep it here as well."""
	from thinknxg_deploy.stack import ssl_check
	from thinknxg_deploy.utils.ansible_runner import extract_marker, failure_message

	doc = frappe.get_doc("Server", server_name)
	doc.check_permission("write")
	email = (email or "").strip()
	problem = ssl_check.validate_email(email)
	if problem:
		frappe.throw(_(problem))
	result = run_playbook(
		server_name=doc.name,
		playbook_path="configure_traefik_resolver.yml",
		extra_vars={"traefik_email": email},
		timeout=180,
	)
	if result.get("status") != "success":
		frappe.throw(_("The certificate email could not be changed: {0}").format(failure_message(result)))
	payload = (extract_marker(result, "THINKNXG_SSL") or [{}])[0]
	doc.db_set("traefik_email", email, update_modified=False)
	return {"status": "success", "changed": bool(isinstance(payload, dict) and payload.get("changed"))}


@frappe.whitelist()
def prepare_server(server_name: str, include_traefik: bool = False):
	"""
	Whitelisted wrapper to prepare a server by installing Docker, Docker Compose, and optionally Traefik.

	Args:
		server_name: Name of the Server document
		include_traefik: Whether to also deploy Traefik (default: False)

	Returns:
		dict with status, message, versions, and log_id
	"""
	if not server_name:
		frappe.throw("Server name is required")

	server = frappe.get_doc("Server", server_name)
	return server.prepare_server(include_traefik=include_traefik)


@frappe.whitelist()
def get_public_key_html() -> str:
	"""Render the server's local SSH public key as HTML instructions for the user.

	This reads a public key from the host running the Frappe app and returns an
	HTML snippet to show in the `public_key` HTML field.
	"""
	public_key = Server._read_local_public_key()
	if not public_key:
		return (
			'<div class="text-muted">No SSH public key found on the server. '
			"Ensure a key exists at ~/.ssh/id_ed25519.pub or ~/.ssh/id_rsa.pub.</div>"
		)

	html = f"""
        <div>
            <p><strong>Server Public Key</strong></p>
            <div style=\"margin: 6px 0;\">
                <button id=\"copy-public-key-btn\" type=\"button\" class=\"btn btn-sm btn-secondary\">Copy Public Key</button>
            </div>
            <pre id=\"server-public-key\" style=\"white-space: pre-wrap; word-break: break-all;\">{frappe.utils.escape_html(public_key)}</pre>
            <p>Copy the above key into <code>~/.ssh/authorized_keys</code> on your remote server.
            Ensure file permissions are correct and SSH is enabled for the configured user.</p>
        </div>
    """
	return html


# ----------------------------------------------------------------------
# Import existing sites (benches thinkNXG Deploy did not deploy)
# ----------------------------------------------------------------------

SCAN_CACHE_TTL = 60 * 60 * 6


def _scan_cache_key(server_name: str) -> str:
	return f"thinknxg_deploy:site_scan:{server_name}"


def _managed_benches(server_name: str) -> dict[str, str]:
	from thinknxg_deploy.stack.site_import import compose_project_name

	managed = {}
	for row in frappe.get_all(
		"thinkNXG Site", filters={"server_name": server_name}, fields=["name", "bench_name"]
	):
		for candidate in {row.name, row.bench_name}:
			if candidate:
				managed[compose_project_name(candidate)] = row.name
	return managed


def _imported(server_name: str) -> dict[str, str]:
	prefix = f"{server_name}::"
	return {
		row.scan_key[len(prefix) :]: row.name
		for row in frappe.get_all(
			"Imported Site", filters={"server": server_name}, fields=["name", "scan_key"]
		)
		if row.scan_key and row.scan_key.startswith(prefix)
	}


@frappe.whitelist()
def start_site_scan(server_name: str) -> dict:
	"""Scan a server for existing benches and sites in the background.

	Every Imported Site of the server is refreshed when the scan finishes.
	"""
	server = frappe.get_doc("Server", server_name)
	server.check_permission("write")
	frappe.cache.set_value(
		_scan_cache_key(server_name),
		{"status": "Scanning", "started_at": str(frappe.utils.now_datetime())},
		expires_in_sec=SCAN_CACHE_TTL,
	)
	frappe.enqueue(
		"thinknxg_deploy.thinknxg_deploy.doctype.server.server.run_site_scan",
		queue="long",
		timeout=60 * 30,
		server_name=server_name,
		job_id=f"thinknxg_site_scan::{server_name}",
		deduplicate=True,
	)
	return {"status": "Scanning"}


def run_site_scan(server_name: str, **_ignored):
	from thinknxg_deploy.utils.ansible_runner import extract_marker, failure_message

	key = _scan_cache_key(server_name)
	try:
		result = run_playbook(
			server_name=server_name, playbook_path="discover_benches.yml", extra_vars={}, timeout=60 * 25
		)
		if result.get("status") != "success":
			raise Exception(failure_message(result))
		payload = (extract_marker(result, "THINKNXG_DISCOVERY") or [None])[-1]
		if not isinstance(payload, dict):
			raise Exception(_("The scan returned no result."))
		state = {
			"status": "Done",
			"scanned_at": str(frappe.utils.now_datetime()),
			"scan": payload,
		}
		frappe.cache.set_value(key, state, expires_in_sec=SCAN_CACHE_TTL)
		for name in frappe.get_all("Imported Site", filters={"server": server_name}, pluck="name"):
			_update_imported_site(frappe.get_doc("Imported Site", name), payload)
		frappe.db.commit()
	except Exception as exc:
		frappe.cache.set_value(
			key, {"status": "Failed", "error": str(exc)[:2000]}, expires_in_sec=SCAN_CACHE_TTL
		)
		frappe.log_error(title=f"Site scan failed: {server_name}")


METRICS_TTL = 60 * 60


def _metrics_key(server_name: str) -> str:
	return f"thinknxg_metrics::{server_name}"


@frappe.whitelist()
def start_metrics(server_name: str) -> dict:
	"""Measure CPU, memory, disk and uptime of a server over SSH, in the background."""
	frappe.get_doc("Server", server_name).check_permission("read")
	frappe.cache.set_value(
		_metrics_key(server_name),
		{"status": "Measuring", "started_at": str(frappe.utils.now_datetime())},
		expires_in_sec=METRICS_TTL,
	)
	frappe.enqueue(
		"thinknxg_deploy.thinknxg_deploy.doctype.server.server.run_metrics",
		queue="default",
		timeout=60 * 5,
		server_name=server_name,
		job_id=f"thinknxg_metrics::{server_name}",
		deduplicate=True,
	)
	return {"status": "Measuring"}


def run_metrics(server_name: str, **_ignored):
	from thinknxg_deploy.utils.ansible_runner import extract_marker, failure_message

	key = _metrics_key(server_name)
	try:
		result = run_playbook(
			server_name=server_name, playbook_path="server_metrics.yml", extra_vars={}, timeout=60 * 4
		)
		if result.get("status") != "success":
			raise Exception(failure_message(result))
		payload = (extract_marker(result, "THINKNXG_METRICS") or [None])[-1]
		if not isinstance(payload, dict) or "cpu_percent" not in payload:
			raise Exception(_("The server returned no measurements."))
		frappe.cache.set_value(
			key,
			{"status": "Done", "measured_at": str(frappe.utils.now_datetime()), "metrics": payload},
			expires_in_sec=METRICS_TTL,
		)
	except Exception as exc:
		frappe.cache.set_value(
			key, {"status": "Failed", "error": str(exc)[:1000]}, expires_in_sec=METRICS_TTL
		)


@frappe.whitelist()
def get_metrics(server_name: str) -> dict:
	"""Last measurement of a server ("Not Measured" when there is none)."""
	frappe.get_doc("Server", server_name).check_permission("read")
	return frappe.cache.get_value(_metrics_key(server_name), use_local_cache=False) or {
		"status": "Not Measured"
	}


USAGE_TTL = 60 * 60


def _usage_key(server_name: str) -> str:
	return f"thinknxg_usage::{server_name}"


def _cleanup_key(server_name: str) -> str:
	return f"thinknxg_cleanup::{server_name}"


@frappe.whitelist()
def start_usage(server_name: str) -> dict:
	"""Find out which sites and containers use the CPU, memory and disk of a server (background)."""
	frappe.get_doc("Server", server_name).check_permission("read")
	frappe.cache.set_value(
		_usage_key(server_name),
		{"status": "Measuring", "started_at": str(frappe.utils.now_datetime())},
		expires_in_sec=USAGE_TTL,
	)
	frappe.enqueue(
		"thinknxg_deploy.thinknxg_deploy.doctype.server.server.run_usage",
		queue="default",
		timeout=60 * 5,
		server_name=server_name,
		job_id=f"thinknxg_usage::{server_name}",
		deduplicate=True,
	)
	return {"status": "Measuring"}


def run_usage(server_name: str, **_ignored):
	from thinknxg_deploy.stack import resources
	from thinknxg_deploy.utils.ansible_runner import extract_marker, failure_message

	key = _usage_key(server_name)
	try:
		result = run_playbook(
			server_name=server_name, playbook_path="server_usage.yml", extra_vars={}, timeout=60 * 4
		)
		if result.get("status") != "success":
			raise Exception(failure_message(result))
		usage = (extract_marker(result, "THINKNXG_USAGE") or [None])[-1]
		if not isinstance(usage, dict) or "containers" not in usage:
			raise Exception(_("The server returned no usage data. Docker may not be installed."))
		metrics = (frappe.cache.get_value(_metrics_key(server_name), use_local_cache=False) or {}).get(
			"metrics"
		)
		summary = resources.summarise(usage)
		by_project = {
			resources.project_of(b): (n, u)
			for n, b, u in frappe.get_all(
				"thinkNXG Site",
				filters={"server_name": server_name, "docstatus": ["<", 2]},
				fields=["name", "bench_name", "site_url"],
				as_list=True,
			)
		}
		for row in summary["sites"]:
			name, url = by_project.get(row["project"], (None, None))
			row["site"], row["site_url"] = name, url
		for row in summary["containers"]:
			row["site_url"] = (by_project.get(row["project"]) or (None, None))[1]
		frappe.cache.set_value(
			key,
			{
				"status": "Done",
				"measured_at": str(frappe.utils.now_datetime()),
				"sites": summary["sites"],
				"containers": summary["containers"][:12],
				"host_top": usage.get("host_top", []),
				"docker_df": usage.get("docker_df", []),
				"journal": usage.get("journal", ""),
				"recommendations": resources.recommend(summary, usage, metrics),
			},
			expires_in_sec=USAGE_TTL,
		)
	except Exception as exc:
		frappe.cache.set_value(key, {"status": "Failed", "error": str(exc)[:1000]}, expires_in_sec=USAGE_TTL)


@frappe.whitelist()
def get_usage(server_name: str) -> dict:
	frappe.get_doc("Server", server_name).check_permission("read")
	return frappe.cache.get_value(_usage_key(server_name), use_local_cache=False) or {
		"status": "Not Measured"
	}


CLEANUP_OPTIONS = ("images", "old_images", "build_cache", "logs", "journal", "apt")
OLD_IMAGE_DAYS = 7


def protected_images() -> list[str]:
	"""Image references something here still depends on: never removed by a cleanup.

	Every site's image (current and previous custom builds), recent upgrades (so a rollback
	has its image), imported sites and the default image of each version."""
	refs: set[str] = set()

	def add(*values):
		refs.update(v.strip() for v in values if v and v.strip())

	sites = frappe.get_all("thinkNXG Site", fields=["docker_image", "custom_image", "previous_custom_image"])
	for s in sites:
		add(s.docker_image)
		for custom in (s.custom_image, s.previous_custom_image):
			if custom:
				add(frappe.db.get_value("Custom Image", custom, "image_tag"))
	cutoff = frappe.utils.add_days(frappe.utils.nowdate(), -60)
	for u in frappe.get_all(
		"Site Upgrade", filters={"creation": [">", cutoff]}, fields=["from_image", "to_image"]
	):
		add(u.from_image, u.to_image)
	for v in frappe.get_all("App Version", fields=["default_docker_image"]):
		add(v.default_docker_image)
	if frappe.get_meta("Imported Site").has_field("docker_image"):
		for i in frappe.get_all("Imported Site", fields=["docker_image"]):
			add(i.docker_image)
	return sorted(refs)


@frappe.whitelist(methods=["POST"])
def start_cleanup(server_name: str, options: list | str | None = None) -> dict:
	"""Free disk space on a server (System Managers only): unused Docker data, big logs, caches."""
	frappe.only_for("System Manager")
	frappe.get_doc("Server", server_name).check_permission("write")
	if isinstance(options, str):
		options = frappe.parse_json(options)
	chosen = {o: True for o in (options or []) if o in CLEANUP_OPTIONS}
	if not chosen:
		frappe.throw(_("Choose what to clean."))
	frappe.cache.set_value(
		_cleanup_key(server_name),
		{"status": "Running", "started_at": str(frappe.utils.now_datetime())},
		expires_in_sec=USAGE_TTL,
	)
	frappe.enqueue(
		"thinknxg_deploy.thinknxg_deploy.doctype.server.server.run_cleanup",
		queue="long",
		timeout=60 * 15,
		server_name=server_name,
		options=chosen,
		user=frappe.session.user,
		job_id=f"thinknxg_cleanup::{server_name}",
		deduplicate=True,
	)
	return {"status": "Running"}


def run_cleanup(server_name: str, options: dict, user: str = "", **_ignored):
	from thinknxg_deploy.utils.ansible_runner import extract_marker, failure_message

	key = _cleanup_key(server_name)
	try:
		result = run_playbook(
			server_name=server_name,
			playbook_path="server_cleanup.yml",
			extra_vars={
				**{o: bool(options.get(o)) for o in CLEANUP_OPTIONS},
				"protected_images": protected_images() if options.get("old_images") else [],
				"old_images_days": OLD_IMAGE_DAYS,
			},
			timeout=60 * 14,
		)
		if result.get("status") != "success":
			raise Exception(failure_message(result))
		out = (extract_marker(result, "THINKNXG_CLEANUP") or [None])[-1]
		if not isinstance(out, dict):
			raise Exception(_("The server returned no result."))
		out["freed_bytes"] = max(0, int(out.get("used_before", 0)) - int(out.get("used_after", 0)))
		frappe.cache.set_value(
			key,
			{"status": "Done", "finished_at": str(frappe.utils.now_datetime()), "result": out},
			expires_in_sec=USAGE_TTL,
		)
		doc = frappe.get_doc("Server", server_name)
		doc.add_comment(
			"Info",
			_("Disk cleanup by {0}: {1} MB freed.").format(user or "system", out["freed_bytes"] // 1024**2),
		)
		frappe.db.commit()
	except Exception as exc:
		frappe.cache.set_value(key, {"status": "Failed", "error": str(exc)[:1000]}, expires_in_sec=USAGE_TTL)


@frappe.whitelist()
def get_cleanup(server_name: str) -> dict:
	frappe.get_doc("Server", server_name).check_permission("read")
	return frappe.cache.get_value(_cleanup_key(server_name), use_local_cache=False) or {"status": "Idle"}


@frappe.whitelist()
def get_site_scan(server_name: str) -> dict:
	"""State of the last scan, with one row per site found."""
	from thinknxg_deploy.stack.site_import import candidates

	frappe.get_doc("Server", server_name).check_permission("read")
	state = frappe.cache.get_value(_scan_cache_key(server_name), use_local_cache=False) or {
		"status": "Not Scanned"
	}
	if state.get("status") != "Done":
		return state
	return {
		"status": "Done",
		"scanned_at": state.get("scanned_at"),
		"rows": candidates(state["scan"], _managed_benches(server_name), _imported(server_name)),
	}


@frappe.whitelist()
def import_sites(server_name: str, ids: list | str) -> list[str]:
	"""Create (or refresh) Imported Site records for the chosen scan rows."""
	from thinknxg_deploy.stack.site_import import site_record

	frappe.get_doc("Server", server_name).check_permission("write")
	frappe.has_permission("Imported Site", "create", throw=True)
	if isinstance(ids, str):
		ids = frappe.parse_json(ids)
	state = frappe.cache.get_value(_scan_cache_key(server_name), use_local_cache=False) or {}
	if state.get("status") != "Done":
		frappe.throw(_("Scan the server again: the last scan result is no longer available."))
	managed = _managed_benches(server_name)
	names = []
	for cid in ids or []:
		values = site_record(state["scan"], cid)
		if not values:
			frappe.throw(_("{0} was not found in the last scan.").format(cid))
		if values["deployment"] == "Docker" and managed.get(values["compose_project"]):
			frappe.throw(
				_("{0} is already managed by thinkNXG Deploy as {1}.").format(
					values["site_name"], managed[values["compose_project"]]
				)
			)
		scan_key = f"{server_name}::{cid}"
		existing = frappe.db.get_value("Imported Site", {"scan_key": scan_key})
		doc = frappe.get_doc("Imported Site", existing) if existing else frappe.new_doc("Imported Site")
		doc.server = server_name
		_apply(doc, values, scan_key, state.get("scanned_at"))
		doc.save()
		names.append(doc.name)
	return names


def _catalog_lookup():
	"""Match an app found on a server to a catalog (Apps) record: by repository
	first, then by package name (the default framework app wins for frappe)."""
	from thinknxg_deploy.stack.site_import import repo_key
	from thinknxg_deploy.thinknxg_deploy.utils.sources import get_default_framework_app

	by_repo, by_package = {}, {}
	for row in frappe.get_all("Apps", fields=["name", "scrubbed_name", "repo_url"], order_by="name"):
		if row.repo_url:
			by_repo.setdefault(repo_key(row.repo_url), row.name)
		if row.scrubbed_name:
			by_package.setdefault(row.scrubbed_name, []).append(row.name)
	default_framework = get_default_framework_app()

	def lookup(package: str, repo_url: str) -> str | None:
		if repo_url and repo_key(repo_url) in by_repo:
			return by_repo[repo_key(repo_url)]
		names = by_package.get(package) or []
		if package == "frappe" and default_framework in names:
			return default_framework
		return names[0] if len(names) == 1 else None

	return lookup


def _apply(doc, values: dict, scan_key: str, scanned_at) -> None:
	catalog = _catalog_lookup()
	apps = values.pop("apps")
	values.pop("scan_key", None)
	doc.update(values)
	doc.scan_key = scan_key
	doc.last_scanned_at = scanned_at or frappe.utils.now_datetime()
	doc.set("apps", [])
	for app in apps:
		doc.append("apps", {**app, "catalog_app": catalog(app["app"], app.get("repo_url") or "")})


def _update_imported_site(doc, scan: dict) -> None:
	from thinknxg_deploy.stack.site_import import site_record

	prefix = f"{doc.server}::"
	values = site_record(scan, (doc.scan_key or "")[len(prefix) :])
	bench_key = (doc.scan_key or "")[len(prefix) :].partition("|")[0]
	stopped = any(
		b.get("key") == bench_key and b.get("running") is False and not b.get("sites")
		for b in scan.get("benches") or []
	)
	if values:
		_apply(doc, values, doc.scan_key, frappe.utils.now_datetime())
	else:
		# A stopped Docker bench cannot be read: keep the last apps.
		doc.status = "Stopped" if stopped else "Not Found"
		doc.last_scanned_at = frappe.utils.now_datetime()
	doc.save(ignore_permissions=True)
