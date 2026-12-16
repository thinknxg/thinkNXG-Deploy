# Copyright (c) 2025, Venkatesh M and contributors
# For license information, please see license.txt

import json
import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import random_string

from thinknxg_deploy.stack import catalog, resources, ssl_check
from thinknxg_deploy.stack.compat import newer_tags
from thinknxg_deploy.stack.gitrepo import REF_TAG, GitClient, GitOperationError
from thinknxg_deploy.stack.redact import redact
from thinknxg_deploy.thinknxg_deploy.utils import sources
from thinknxg_deploy.utils.ansible_runner import extract_marker, failure_message, run_playbook


class thinkNXGSite(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from thinknxg_deploy.thinknxg_deploy.doctype.app_install_item.app_install_item import AppInstallItem

		admin_password: DF.Password
		amended_from: DF.Link | None
		bench_name: DF.Data
		custom_image: DF.Link | None
		db_password: DF.Password | None
		db_username: DF.Data | None
		docker_image: DF.Data | None
		framework_app: DF.Link | None
		frappe_version: DF.Link | None
		install_apps: DF.Table[AppInstallItem]
		is_custom: DF.Check
		last_deployed_at: DF.Datetime | None
		server_name: DF.Link
		site_url: DF.Data | None
		resource_profile: DF.Literal["Standard", "Light", "Minimal"]
		ssl_checked_on: DF.Datetime | None
		ssl_enabled: DF.Check
		ssl_expires_on: DF.Date | None
		ssl_issuer: DF.Data | None
		ssl_message: DF.SmallText | None
		ssl_status: DF.Data | None
		status: DF.Literal[
			"Not Deployed",
			"Building",
			"Build Failed",
			"Ready To Deploy",
			"Deploying",
			"Deployed",
			"Upgrading",
			"Failed",
			"Stopped",
		]
		username: DF.Data | None
	# end: auto-generated types

	def before_insert(self):
		self._ensure_password()
		self.created_by = self.created_by or frappe.session.user

	def after_insert(self):
		bench_name = self.bench_name or self.name
		self.bench_name = bench_name

		if not self.site_url:
			self.site_url = self._generate_site_url(bench_name)

		self.flags.ignore_validate = True
		self.save(ignore_permissions=True)

	def before_save(self):
		if self.docstatus == 1:
			return
		if self.is_custom and self.custom_image and self.has_value_changed("custom_image"):
			self._sync_from_custom_image()

	def validate(self):
		self.validate_server()
		if self.docstatus == 0:
			self._ensure_password()
			self.frappe_version = self.frappe_version or sources.get_default_version_name()
			self.framework_app = self.framework_app or sources.get_default_framework_app()
		if self.bench_name and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", self.bench_name):
			frappe.throw(_("Bench name may only contain letters, digits, dashes and underscores."))
		if self.site_url:
			self.site_url = self.site_url.strip().lower()
			if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", self.site_url):
				frappe.throw(_("Site URL must be a plain domain name, e.g. erp.example.com"))
		if self.is_custom and self.custom_image:
			image = frappe.db.get_value(
				"Custom Image", self.custom_image, ["frappe_version", "framework_app"], as_dict=True
			)
			if image and self.docstatus == 0:
				self.frappe_version = image.frappe_version or self.frappe_version
				self.framework_app = image.framework_app or self.framework_app

	def on_submit(self):
		if self.is_custom and self.custom_image:
			build_status = frappe.db.get_value("Custom Image", self.custom_image, "build_status")
			if build_status in ("Draft", "Queued", "Building"):
				self.db_set("status", "Building")
			elif build_status == "Failed":
				self.db_set("status", "Build Failed")

	def validate_server(self):
		linked_server = (self.server_name or "").strip()
		if not linked_server:
			frappe.throw(_("Please select a Server before deploying."))
		if not frappe.db.exists("Server", linked_server):
			frappe.throw(_("Linked Server '{0}' does not exist.").format(linked_server))
		server = frappe.get_cached_doc("Server", linked_server)
		if getattr(server, "verify_status", "Not Verified") != "Prepared":
			frappe.throw(_("Server is not prepared. Please verify and prepare the server first."))
		return server

	def _ensure_password(self):
		if not self.admin_password:
			self.admin_password = random_string(16)
		if not self.db_password:
			self.db_password = random_string(16)

	def _sync_from_custom_image(self):
		self.set("install_apps", [])
		custom = frappe.get_cached_doc("Custom Image", self.custom_image)
		self.frappe_version = custom.frappe_version
		self.framework_app = custom.framework_app
		for row in custom.apps_config:
			self.append(
				"install_apps",
				{
					"app_name": row.app_name,
					"ref_type": row.ref_type,
					"ref": row.ref,
					"resolved_commit": row.resolved_commit,
					"installed_version": row.installed_version,
				},
			)

	# ------------------------------------------------------------------
	# Deployment
	# ------------------------------------------------------------------

	def get_version_doc(self):
		return sources.get_version(self.frappe_version or sources.get_default_version_name())

	def get_docker_image(self) -> str:
		"""Image to deploy: the built custom image, the given prebuilt image or the version default."""
		if self.is_custom and self.custom_image:
			image = frappe.db.get_value(
				"Custom Image", self.custom_image, ["image_tag", "build_status"], as_dict=True
			)
			if not image or image.build_status != "Built" or not image.image_tag:
				frappe.throw(_("Custom image {0} has not been built yet.").format(self.custom_image))
			return image.image_tag
		return self.docker_image or self.get_version_doc().default_docker_image

	def get_install_order(self) -> list[str]:
		"""Packages to install on the new site, dependencies first, framework excluded."""
		packages = []
		for row in self.get("install_apps"):
			if not row.app_name:
				continue
			app = frappe.get_cached_doc("Apps", row.app_name)
			if app.is_framework or not app.scrubbed_name:
				continue
			packages.append(app.scrubbed_name)
		return packages

	def get_stack_vars(self, docker_image: str | None = None) -> dict:
		version = self.get_version_doc()
		return {
			"ssl_enabled": int(self.ssl_enabled or 0),
			"docker_image": docker_image or self.get_docker_image(),
			"frappe_version_label": version.version,
			"mariadb_image": version.mariadb_image or "mariadb:11.8",
			"mariadb_args": [a.strip() for a in (version.mariadb_args or "").splitlines() if a.strip()],
			"mariadb_healthcheck": version.mariadb_healthcheck
			or "healthcheck.sh --connect --innodb_initialized",
			"redis_image": version.redis_image or "redis:8.6-alpine",
			"site_url": self.site_url or "",
			"bench_name": self.bench_name or "",
			# kept in every render (deploy, upgrade, rollback) so a profile survives them
			**resources.profile_vars(self.resource_profile),
		}

	def get_deployment_vars(self) -> dict:
		"""Prepare all variables needed for deployment"""
		stack = self.get_stack_vars()
		stack.update(
			{
				"install_apps_csv": ",".join(self.get_install_order()),
				"admin_password": self.get_password("admin_password"),
				"db_username": self.db_username or "root",
				"db_password": self.get_password("db_password"),
			}
		)
		return stack

	def _secrets(self) -> list[str]:
		return [
			self.get_password("admin_password", raise_exception=False),
			self.get_password("db_password", raise_exception=False),
		]

	def _generate_site_url(self, bench_name: str) -> str:
		"""Generate a traefik.me domain for the site based on bench name and server IP."""
		server = frappe.get_cached_doc("Server", self.server_name)
		site_prefix = re.sub(r"[^a-z0-9-]", "-", bench_name.lower())
		return f"{site_prefix}.{server.server_ip}.traefik.me"

	def _run(self, playbook: str, extra_vars: dict | None = None, timeout: int = 60 * 15) -> dict:
		extra = {"bench_name": self.bench_name, "site_url": self.site_url}
		extra.update(extra_vars or {})
		result = run_playbook(
			server_name=self.server_name,
			playbook_path=playbook,
			extra_vars=extra,
			secrets=self._secrets(),
			timeout=timeout,
		)
		if result.get("status") != "success":
			raise Exception(f"{playbook}: {redact(failure_message(result), self._secrets())}")
		return result

	def _fail(self, title: str, exc: Exception) -> dict:
		frappe.log_error(redact(frappe.get_traceback(), self._secrets()), title)
		self.reload()
		self.status = "Failed"
		self.save()
		return {"status": 500, "message": redact(frappe.utils.cstr(exc), self._secrets())}

	@frappe.whitelist()
	def prepare_for_deployment(self) -> dict:
		"""Validate and prepare the site. Recorded as a Deployment Run, so a later failure can be
		resumed from here instead of starting again."""
		from thinknxg_deploy.thinknxg_deploy.doctype.deployment_run import deployment_run as runs

		self.check_permission("write")
		self.validate_server()
		if self.status in ("Building", "Build Failed"):
			frappe.throw(_("The custom image is not built yet."))
		run = runs.start_run(self.name, "Initial")
		run.flags.ignore_permissions = True
		run.save()
		frappe.db.commit()
		return runs.execute_run(run.name, until="render")

	@frappe.whitelist()
	def deploy_site(self) -> dict:
		"""Start the site. A prepared site is deployed as a background Deployment Run (services, site
		creation, app installation, health checks); a stopped site is simply started again."""
		from thinknxg_deploy.thinknxg_deploy.doctype.deployment_run import deployment_run as runs

		self.check_permission("write")
		self.validate_server()
		if self.status != "Stopped":
			return runs.deploy_prepared(self.name)
		try:
			self._run("compose_up.yml", timeout=60 * 30)
			self.status = "Deployed"
			self.save()
			self._submit_when_deployed()
			frappe.enqueue_doc(
				"thinkNXG Site",
				self.name,
				"refresh_installed_versions",
				queue="long",
				enqueue_after_commit=True,
			)
			return {"status": 200, "message": _("Deployment completed successfully")}
		except Exception as exc:
			return self._fail("deploy_site failed", exc)

	# ------------------------------------------------------------------
	# HTTPS / Let's Encrypt
	# ------------------------------------------------------------------

	def _server_ip(self) -> str:
		ip = frappe.db.get_value("Server", self.server_name, "server_ip")
		if not ip:
			frappe.throw(_("The server has no IP address."))
		return ip

	def _store_ssl(self, **values) -> None:
		"""Write the certificate summary without touching the document's modified time."""
		values["ssl_checked_on"] = frappe.utils.now_datetime()
		for key, value in values.items():
			frappe.db.set_value("thinkNXG Site", self.name, key, value, update_modified=False)

	def _profile_key(self) -> str:
		return f"thinknxg_profile::{self.name}"

	@frappe.whitelist()
	def set_resource_profile(self, profile: str) -> dict:
		"""Change how this site's containers share the server (priorities, caps, web workers).

		Runs in the background: recreating the containers can take longer than a web request may."""
		self.check_permission("write")
		if profile not in resources.PROFILES:
			frappe.throw(_("Unknown profile."))
		if self.status != "Deployed":
			frappe.throw(_("The site must be deployed before its profile can be changed."))
		current = frappe.cache.get_value(self._profile_key(), use_local_cache=False) or {}
		if current.get("status") == "Running":
			frappe.throw(_("A profile change is already running for this site."))
		frappe.cache.set_value(
			self._profile_key(),
			{"status": "Running", "profile": profile, "started_at": str(frappe.utils.now_datetime())},
			expires_in_sec=60 * 60 * 24,
		)
		frappe.enqueue_doc(
			"thinkNXG Site",
			self.name,
			"run_resource_profile",
			queue="long",
			timeout=60 * 15,
			enqueue_after_commit=True,
			profile=profile,
			user=frappe.session.user,
		)
		return {"status": "Running", "profile": profile}

	def run_resource_profile(self, profile: str, user: str = ""):
		key = self._profile_key()
		try:
			self._run("apply_resource_profile.yml", resources.profile_vars(profile), timeout=60 * 12)
			self.db_set("resource_profile", profile, update_modified=False)
			self.add_comment(
				"Info", _("Resource profile set to {0} by {1}.").format(profile, user or "system")
			)
			frappe.db.commit()
			frappe.cache.set_value(
				key,
				{"status": "Done", "profile": profile, "finished_at": str(frappe.utils.now_datetime())},
				expires_in_sec=60 * 60 * 24,
			)
		except Exception as exc:
			frappe.log_error(redact(frappe.get_traceback(), self._secrets()), "apply_resource_profile failed")
			frappe.cache.set_value(
				key,
				{
					"status": "Failed",
					"profile": profile,
					"error": redact(frappe.utils.cstr(exc), self._secrets())[:1500],
				},
				expires_in_sec=60 * 60 * 24,
			)

	@frappe.whitelist()
	def resource_profile_status(self) -> dict:
		self.check_permission("read")
		return frappe.cache.get_value(self._profile_key(), use_local_cache=False) or {"status": "Idle"}

	@frappe.whitelist()
	def ssl_prerequisites(self) -> dict:
		"""DNS and port 80/443 checks that must pass before a certificate can be issued."""
		self.check_permission("read")
		result = ssl_check.check_prerequisites(self.site_url, self._server_ip())
		result["domain"] = ssl_check.clean_domain(self.site_url)
		result["server_ip"] = self._server_ip()
		result["ssl_enabled"] = int(self.ssl_enabled or 0)
		return result

	@frappe.whitelist()
	def ssl_check_certificate(self) -> dict:
		"""Read the certificate the site presents and keep a summary on the site."""
		self.check_permission("read")
		info = ssl_check.certificate_status(self.site_url, self._server_ip())
		if not self.ssl_enabled and info["status"] in ("Default Certificate", "Unreachable"):
			info["status"] = "Not Enabled"
			info["message"] = _("HTTPS is off for this site.")
		if frappe.has_permission("thinkNXG Site", "write", doc=self):
			self._store_ssl(
				ssl_status=info["status"],
				ssl_issuer=info.get("issuer") or "",
				ssl_expires_on=info.get("expires_on"),
				ssl_message=info.get("message", "")[:500],
			)
		return info

	@frappe.whitelist()
	def set_ssl(self, enable: int = 1, skip_checks: int = 0) -> dict:
		"""Turn HTTPS with a Let's Encrypt certificate on or off for this site.

		Turning it on requires that DNS points to the server and ports 80 and 443 are reachable,
		because Let's Encrypt validates the domain over port 443."""
		self.check_permission("write")
		if self.status != "Deployed":
			frappe.throw(_("The site must be deployed before HTTPS can be changed."))
		enable = int(enable)
		if enable:
			problem = ssl_check.validate_domain(self.site_url)
			if problem:
				frappe.throw(_(problem))
			if not int(skip_checks):
				pre = ssl_check.check_prerequisites(self.site_url, self._server_ip())
				if not pre["ok"]:
					failed = "; ".join(c["message"] for c in pre["checks"] if not c["ok"])
					frappe.throw(_("HTTPS cannot be enabled yet: {0}").format(failed))
		result = self._run("set_site_ssl.yml", {"ssl_enable": bool(enable)}, timeout=60 * 5)
		payload = (extract_marker(result, "THINKNXG_SSL") or [{}])[0]
		self.db_set("ssl_enabled", enable, update_modified=False)
		self._store_ssl(
			ssl_status="Pending" if enable else "Not Enabled",
			ssl_message=_(
				"Waiting for Let's Encrypt to issue the certificate. This takes under a minute once DNS is correct."
			)
			if enable
			else _("HTTPS is off for this site."),
			ssl_issuer="",
			ssl_expires_on=None,
		)
		self.add_comment(
			"Info",
			_("HTTPS {0} by {1}.").format(_("enabled") if enable else _("disabled"), frappe.session.user),
		)
		return {
			"status": "success",
			"changed": bool(payload.get("changed")) if isinstance(payload, dict) else True,
			"ssl_enabled": enable,
		}

	@frappe.whitelist()
	def ssl_diagnostics(self) -> dict:
		"""Why a certificate is not issued: Traefik state, resolver, and recent Let's Encrypt messages."""
		self.check_permission("write")
		result = self._run("ssl_diagnostics.yml", timeout=60 * 3)
		payload = (extract_marker(result, "THINKNXG_SSL_DIAG") or [{}])[0]
		if not isinstance(payload, dict):
			payload = {}
		log = [redact(str(line), self._secrets())[:400] for line in payload.get("log") or []]
		findings = ssl_check.explain_acme_log(log)
		advice = []
		if not payload.get("installed"):
			advice.append(_("Traefik is not installed on this server, so no certificate can be issued."))
		elif not payload.get("running"):
			advice.append(_("Traefik is installed but not running."))
		elif not payload.get("resolver"):
			advice.append(
				_(
					"Traefik has no Let's Encrypt resolver with the TLS challenge. Configure it on the server page."
				)
			)
		return {
			"traefik_installed": bool(payload.get("installed")),
			"traefik_running": bool(payload.get("running")),
			"resolver_ready": bool(payload.get("resolver")),
			"certificate_email": payload.get("email") or "",
			"findings": findings,
			"advice": advice,
			"log": log,
		}

	def set_admin_password(self, new_password: str) -> None:
		"""Change the Administrator password on the running site, then keep our stored copy in step.

		The password travels to the server in a file Ansible does not log, is read from stdin inside
		the container, and is never part of a command line, a log line or a return value."""
		if self.docstatus != 1 or self.status != "Deployed":
			frappe.throw(_("The site must be deployed before its password can be changed."))
		from frappe.utils.password import set_encrypted_password

		secrets = [*self._secrets(), new_password]
		try:
			result = run_playbook(
				server_name=self.server_name,
				playbook_path="change_admin_password.yml",
				extra_vars={
					"bench_name": self.bench_name,
					"site_url": self.site_url,
					"new_password": new_password,
				},
				secrets=secrets,
				timeout=180,
			)
		except Exception as exc:
			raise Exception(redact(frappe.utils.cstr(exc), secrets)) from None
		if result.get("status") != "success":
			raise Exception(redact(failure_message(result), secrets))
		set_encrypted_password("thinkNXG Site", self.name, new_password, "admin_password")

	def _submit_when_deployed(self):
		"""A site that is running must be a submitted record: backups, upgrades, migrations and
		restores only work on those. Deploying from a draft used to leave it a draft."""
		try:
			self.reload()
			if self.docstatus == 0 and self.status == "Deployed":
				self.submit()
		except Exception:
			frappe.log_error(
				redact(frappe.get_traceback(), self._secrets()), "Could not submit deployed site"
			)

	@frappe.whitelist()
	def stop_site(self) -> dict:
		self.check_permission("write")
		try:
			self._run("stop_all_containers.yml")
			self.status = "Stopped"
			self.save()
			return {"status": 200, "message": _("All containers stopped successfully")}
		except Exception as exc:
			return self._fail("stop_all_containers failed", exc)

	@frappe.whitelist()
	def remove_site(self) -> dict:
		self.check_permission("write")
		try:
			self._run("destroy_site.yml")
			self.status = "Stopped"
			self.save()
			return {"status": 200, "message": _("Site destroyed successfully")}
		except Exception as exc:
			return self._fail("destroy_site.yml failed", exc)

	@frappe.whitelist()
	def restart_site(self) -> dict:
		self.check_permission("write")
		try:
			self._run("restart_site.yml")
			self.status = "Deployed"
			self.save()
			return {"status": 200, "message": _("Site restarted successfully")}
		except Exception as exc:
			return self._fail("restart_site.yml failed", exc)

	# ------------------------------------------------------------------
	# Maintenance: versions, updates, backups, upgrades
	# ------------------------------------------------------------------

	def _migrate_key(self) -> str:
		return f"thinknxg_migrate::{self.name}"

	@frappe.whitelist()
	def migrate_now(self, take_backup: int = 1, restart: int = 1) -> dict:
		"""Run `bench migrate` (and restart the containers) in the background."""
		self.check_permission("write")
		if self.status != "Deployed":
			frappe.throw(_("Only deployed sites can be migrated."))
		current = frappe.cache.get_value(self._migrate_key(), use_local_cache=False) or {}
		if current.get("status") == "Running":
			frappe.throw(_("A migrate is already running for this site."))
		frappe.cache.set_value(
			self._migrate_key(),
			{"status": "Running", "step": "Queued", "started_at": str(frappe.utils.now_datetime())},
			expires_in_sec=60 * 60 * 24,
		)
		frappe.enqueue_doc(
			"thinkNXG Site",
			self.name,
			"run_migrate",
			queue="long",
			timeout=60 * 70,
			enqueue_after_commit=True,
			take_backup=int(take_backup),
			restart=int(restart),
		)
		return {"status": "queued", "message": _("Migrate queued")}

	def run_migrate(self, take_backup: int = 1, restart: int = 1):
		key = self._migrate_key()
		started = str(frappe.utils.now_datetime())

		def put(**state):
			frappe.cache.set_value(key, {"started_at": started, **state}, expires_in_sec=60 * 60 * 24)

		try:
			if take_backup:
				put(status="Running", step="Taking backup")
				self.take_backup()
			put(status="Running", step="Migrating")
			self._run("migrate_site.yml", {"restart": bool(restart)}, timeout=60 * 40)
			put(status="Done", step="Finished", finished_at=str(frappe.utils.now_datetime()))
		except Exception as exc:
			frappe.log_error(redact(frappe.get_traceback(), self._secrets()), "migrate_site failed")
			put(
				status="Failed",
				step="Failed",
				error=redact(frappe.utils.cstr(exc), self._secrets())[:1500],
				finished_at=str(frappe.utils.now_datetime()),
			)

	@frappe.whitelist()
	def migrate_status(self) -> dict:
		self.check_permission("read")
		return frappe.cache.get_value(self._migrate_key(), use_local_cache=False) or {"status": "Idle"}

	@frappe.whitelist()
	def refresh_installed_versions(self) -> dict:
		"""Read `bench version` and the build manifest from the running stack."""
		self.check_permission("read")
		result = self._run("inspect_site.yml", timeout=60 * 5)
		payload = (extract_marker(result, "THINKNXG_INSPECT") or [{}])[0]
		versions, manifest = {}, {}
		try:
			for entry in json.loads(payload.get("versions") or "[]"):
				versions[entry.get("app")] = entry.get("version")
		except (ValueError, AttributeError):
			pass
		try:
			manifest = {a["app"]: a for a in json.loads(payload.get("manifest") or "{}").get("apps", [])}
		except (ValueError, AttributeError):
			pass

		self.framework_version_installed = versions.get("frappe") or (manifest.get("frappe") or {}).get(
			"version"
		)
		for row in self.install_apps:
			package = frappe.db.get_value("Apps", row.app_name, "scrubbed_name")
			row.installed_version = versions.get(package) or (manifest.get(package) or {}).get("version")
			if (manifest.get(package) or {}).get("commit"):
				row.resolved_commit = manifest[package]["commit"]
		self.save(ignore_permissions=True)
		return {"framework": self.framework_version_installed, "apps": versions}

	@frappe.whitelist()
	def check_for_updates(self) -> dict:
		"""Compare installed commits / tags with the configured repositories."""
		self.check_permission("read")
		client = GitClient()
		results, any_update = [], False

		def check(app_name, current_ref, current_ref_type, current_commit):
			app_doc = frappe.get_doc("Apps", app_name)
			repo = sources.parse_app_repo(app_doc)
			refs = client.ls_remote(repo, sources.get_credentials(app_doc))
			ref = current_ref or sources.ref_for_version(app_doc, self.frappe_version)[1]
			entry = {"app_name": app_name, "ref": ref, "current_commit": current_commit}
			if (current_ref_type == REF_TAG) or (ref in refs.tags and ref not in refs.branches):
				newer = newer_tags(ref, refs.tags.keys())
				entry.update(
					{"ref_type": REF_TAG, "latest_ref": newer[0] if newer else ref, "newer_tags": newer[:10]}
				)
				entry["latest_commit"] = refs.tags.get(entry["latest_ref"])
				entry["update_available"] = bool(newer)
			else:
				latest = refs.branches.get(ref)
				if latest is None:
					raise GitOperationError(_("Branch {0} no longer exists in {1}.").format(ref, repo.url))
				entry.update({"ref_type": "Branch", "latest_ref": ref, "latest_commit": latest})
				entry["update_available"] = bool(current_commit) and latest != current_commit
				entry["unknown_current"] = not current_commit
			return entry

		framework = {}
		if self.is_custom and self.custom_image:
			image = frappe.get_doc("Custom Image", self.custom_image)
			try:
				framework = check(image.framework_app, image.framework_ref, None, image.framework_commit)
			except Exception as exc:
				framework = {"app_name": image.framework_app, "error": redact(str(exc))}
			any_update = any_update or framework.get("update_available", False)

		for row in self.install_apps:
			try:
				entry = check(row.app_name, row.ref, row.ref_type, row.resolved_commit)
			except Exception as exc:
				entry = {"app_name": row.app_name, "error": redact(str(exc)), "update_available": False}
			row.latest_commit = entry.get("latest_commit")
			row.available_ref = entry.get("latest_ref") if entry.get("ref_type") == REF_TAG else None
			row.update_available = int(bool(entry.get("update_available")))
			any_update = any_update or row.update_available
			results.append(entry)

		self.updates_available = int(bool(any_update))
		self.last_checked_for_updates = frappe.utils.now_datetime()
		self.save(ignore_permissions=True)
		return {"framework": framework, "apps": results, "updates_available": bool(any_update)}

	def take_backup(self) -> dict:
		result = self._run("backup_site.yml", timeout=60 * 60)
		backup = (extract_marker(result, "THINKNXG_BACKUP") or [{}])[0]
		self.db_set(
			{"last_backup_at": frappe.utils.now_datetime(), "last_backup_path": backup.get("host_path")}
		)
		return backup

	@frappe.whitelist()
	def backup_now(self) -> dict:
		self.check_permission("write")
		if self.status != "Deployed":
			frappe.throw(_("Only deployed sites can be backed up."))
		frappe.enqueue_doc(
			"thinkNXG Site",
			self.name,
			"take_backup",
			queue="long",
			timeout=60 * 70,
			enqueue_after_commit=True,
		)
		return {"status": "queued", "message": _("Backup queued")}

	@frappe.whitelist()
	def create_upgrade(self, apps: list | str | None = None, include_framework: int = 1) -> str:
		"""Create a draft Site Upgrade pre-filled with the site's apps."""
		self.check_permission("write")
		if self.docstatus != 1 or self.status != "Deployed":
			frappe.throw(_("Only deployed sites can be upgraded."))
		if not (self.is_custom and self.custom_image):
			frappe.throw(_("Upgrades require a site deployed from a thinkNXG custom image."))
		selected = set(frappe.parse_json(apps) if isinstance(apps, str) else (apps or []))
		upgrade = frappe.new_doc("Site Upgrade")
		upgrade.site = self.name
		upgrade.frappe_version = self.frappe_version
		upgrade.include_framework = int(include_framework)
		for row in self.install_apps:
			upgrade.append(
				"apps",
				{
					"app_name": row.app_name,
					"upgrade": 1 if not selected or row.app_name in selected else 0,
					"current_ref": row.ref,
					"current_commit": row.resolved_commit,
					"current_version": row.installed_version,
					"target_ref_type": REF_TAG if row.available_ref else row.ref_type,
					"target_ref": row.available_ref or None,
				},
			)
		upgrade.insert()
		return upgrade.name


@frappe.whitelist()
def prepare_for_deployment(site_name: str) -> dict:
	doc = frappe.get_doc("thinkNXG Site", site_name)
	return doc.prepare_for_deployment()


@frappe.whitelist()
def get_site_credentials(site_name: str) -> dict:
	"""Username and admin password of a site (owner / permitted users only)."""
	doc = frappe.get_doc("thinkNXG Site", site_name)
	doc.check_permission("read")
	return {
		"username": doc.username or "Administrator",
		"password": doc.get_password("admin_password", raise_exception=False) or "",
	}


@frappe.whitelist()
def deploy_site(site_name: str) -> dict:
	doc = frappe.get_doc("thinkNXG Site", site_name)
	return doc.deploy_site()


@frappe.whitelist()
def rebuild_custom_image_for_site(site_name: str) -> dict:
	"""Retry a failed image build for a site created by the installer."""
	try:
		site = frappe.get_doc("thinkNXG Site", site_name)
		site.check_permission("write")
		if not site.custom_image:
			frappe.throw(_("Site {0} does not use a custom image.").format(site_name))
		image = frappe.get_doc("Custom Image", site.custom_image)
		image.enqueue_build_custom_image()
		site.db_set("status", "Building")
		return {"status": "success", "message": _("Rebuild queued")}
	except Exception as e:
		return {"status": "error", "message": redact(str(e))}


@frappe.whitelist()
def check_site_updates(site_name: str) -> dict:
	return frappe.get_doc("thinkNXG Site", site_name).check_for_updates()


@frappe.whitelist()
def get_versions() -> list[dict]:
	"""Enabled Frappe versions for selectors (newest first)."""
	return frappe.get_all(
		"App Version",
		filters={"enabled": 1},
		fields=["name", "version", "scrubbed_version", "major", "is_default", "badge_image", "description"],
		order_by="major desc",
	) or [dict(v, name=v["scrubbed_version"]) for v in catalog.get_framework_versions()]
