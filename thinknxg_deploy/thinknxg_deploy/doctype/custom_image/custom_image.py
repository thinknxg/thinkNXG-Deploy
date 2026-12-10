# Copyright (c) 2025, Venkatesh M and contributors
# For license information, please see license.txt

import json
import re
from typing import Any

import frappe
from frappe import _
from frappe.model.document import Document

from thinknxg_deploy.stack import incremental
from thinknxg_deploy.stack.gitrepo import RepoValidationError, validate_ref
from thinknxg_deploy.stack.redact import redact
from thinknxg_deploy.stack.sshbuild import SSHBundle
from thinknxg_deploy.thinknxg_deploy.utils import sources
from thinknxg_deploy.utils.ansible_runner import extract_marker, failure_message, run_playbook


class CustomImage(Document):
	"""A Docker image containing a framework source plus a set of apps.

	Every build gets a unique tag so earlier images stay on the server and can
	be used for rollback.
	"""

	def validate(self):
		self.image_name = (self.image_name or "").strip()
		if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,100}", self.image_name or ""):
			frappe.throw(
				_("Image name may only contain letters, digits, spaces, dots, dashes and underscores.")
			)
		self.frappe_version = self.frappe_version or sources.get_default_version_name()
		self.framework_app = self.framework_app or sources.get_default_framework_app()
		sources.get_version(self.frappe_version)

		if not frappe.db.get_value("Apps", self.framework_app, "is_framework"):
			frappe.throw(_("{0} is not a framework source.").format(self.framework_app))
		try:
			if self.framework_ref:
				self.framework_ref = validate_ref(self.framework_ref)
			for row in self.apps_config:
				if row.ref:
					row.ref = validate_ref(row.ref)
		except RepoValidationError as exc:
			frappe.throw(_(str(exc)))

		sources.assert_can_use(frappe.get_cached_doc("Apps", self.framework_app))
		seen = set()
		for row in self.apps_config:
			sources.assert_can_use(frappe.get_cached_doc("Apps", row.app_name))
			if row.app_name in seen:
				frappe.throw(_("App {0} is listed more than once.").format(row.app_name))
			seen.add(row.app_name)
			if frappe.db.get_value("Apps", row.app_name, "is_framework"):
				frappe.throw(
					_("{0} is a framework source. Select it as the Framework Source instead.").format(
						row.app_name
					)
				)

		self.created_by = self.created_by or frappe.session.user
		self.apps_json = sources.dumps(self._apps_rows_preview())

	# ------------------------------------------------------------------
	# apps.json
	# ------------------------------------------------------------------

	def _row_ref(self, row) -> str:
		if row.ref:
			return row.ref
		app_doc = frappe.get_cached_doc("Apps", row.app_name)
		return sources.ref_for_version(app_doc, self.frappe_version)[1]

	def _framework_ref(self) -> str:
		if self.framework_ref:
			return self.framework_ref
		fw_doc = frappe.get_cached_doc("Apps", self.framework_app)
		return sources.ref_for_version(fw_doc, self.frappe_version)[1]

	def _rows(self) -> list[dict]:
		return [
			{
				"app_name": row.app_name,
				"ref": self._row_ref(row),
				"commit": row.resolved_commit,
				"pin_commit": row.pin_commit,
			}
			for row in self.apps_config
			if row.app_name
		]

	def _apps_rows_preview(self) -> list[dict]:
		try:
			return sources.build_apps_json(self._rows(), with_credentials=False)
		except frappe.ValidationError:
			return []

	def generate_apps_json(self, with_credentials: bool = False, ssh_bundle=None) -> str:
		"""apps.json in install order. Credentials are only included on request
		and such output is only ever passed to the build as a secret."""
		return json.dumps(
			sources.build_apps_json(self._rows(), with_credentials=with_credentials, ssh_bundle=ssh_bundle),
			indent=2,
		)

	# ------------------------------------------------------------------
	# Compatibility
	# ------------------------------------------------------------------

	def run_compatibility_check(self) -> dict:
		"""Resolve every ref to a commit, validate the stack and order the apps."""
		report = sources.check_stack(
			frappe_version=self.frappe_version,
			framework_app=self.framework_app,
			framework_ref=self.framework_ref or None,
			apps=[
				{"app_name": row.app_name, "ref": row.ref, "ref_type": row.ref_type if row.ref else None}
				for row in self.apps_config
				if row.app_name
			],
		)
		self.compatibility_report = sources.dumps(report)
		if report["ok"]:
			self.framework_ref = self.framework_ref or report["framework"]["ref"]
			if not (self.framework_pin_commit and self.framework_commit):
				self.framework_commit = report["framework"]["commit"]
			by_name = {row.app_name: row for row in self.apps_config}
			for name, ref in report["refs"].items():
				row = by_name[name]
				row.ref = row.ref or ref["ref"]
				row.ref_type = ref["ref_type"]
				if not (row.pin_commit and row.resolved_commit):
					row.resolved_commit = ref["commit"]
			order = {name: idx for idx, name in enumerate(report["ordered_apps"])}
			self.apps_config.sort(key=lambda row: order.get(row.app_name, 999))
			for idx, row in enumerate(self.apps_config, start=1):
				row.idx = idx
		return report

	@frappe.whitelist()
	def check_compatibility(self) -> dict:
		self.check_permission("write")
		report = self.run_compatibility_check()
		if self.docstatus == 0 and self.build_status in ("Draft", "Failed", "Built"):
			self.save()
		return report

	@frappe.whitelist()
	def preview_apps_json_for_form(self) -> dict[str, Any]:
		"""Credential-free apps.json preview for the form."""
		try:
			apps = json.loads(self.generate_apps_json(with_credentials=False))
			return {
				"success": True,
				"apps_json": json.dumps(apps, indent=2),
				"app_count": len(apps),
				"framework": {"app": self.framework_app, "ref": self._framework_ref()},
				"apps_summary": [
					{"name": a["url"].rstrip("/").split("/")[-1], "url": a["url"], "branch": a["branch"]}
					for a in apps
				],
			}
		except Exception as e:
			return {
				"success": False,
				"error": redact(str(e)),
				"apps_json": "",
				"app_count": 0,
				"apps_summary": [],
			}

	# ------------------------------------------------------------------
	# Build
	# ------------------------------------------------------------------

	def _new_image_tag(self) -> str:
		repo = re.sub(r"[^a-z0-9._-]+", "-", self.image_name.lower()).strip("-.") or "thinknxg-stack"
		return f"{repo}:{frappe.utils.now_datetime().strftime('%Y%m%d%H%M%S')}"

	def get_build_vars(self) -> tuple[dict, list[str]]:
		"""Extra vars for build_custom_image.yml and the secrets they contain."""
		version = sources.get_version(self.frappe_version)
		ssh_bundle = SSHBundle()
		frappe_path = sources.framework_build_source(
			self.framework_app, with_credentials=True, ssh_bundle=ssh_bundle
		)
		apps_json = self.generate_apps_json(with_credentials=True, ssh_bundle=ssh_bundle)
		ssh_bundle_json = ssh_bundle.dumps()
		secrets = [apps_json, frappe_path, ssh_bundle_json, *ssh_bundle.secrets()]
		for name in [row.app_name for row in self.apps_config] + [self.framework_app]:
			creds = sources.get_credentials(frappe.get_cached_doc("Apps", name))
			if creds:
				secrets.extend(creds.secrets())
		return (
			{
				"image_name": self.image_tag,
				"frappe_branch": self._framework_ref(),
				"frappe_commit": self.framework_commit if self.framework_pin_commit else "",
				"base_image_prefix": version.base_image_prefix or "frappe",
				"base_image_tag": version.base_image_tag or version.scrubbed_version,
				"frappe_docker_repo": version.frappe_docker_repo or "https://github.com/frappe/frappe_docker",
				"frappe_docker_ref": version.frappe_docker_ref or "main",
				"apps_json": apps_json,
				"frappe_path": frappe_path,
				"ssh_bundle": ssh_bundle_json,
				"need_ssh": bool(ssh_bundle),
			},
			secrets,
		)

	def _changed_packages(self) -> list[str]:
		"""Packages an incremental build fetches again: every app that is not
		kept at its deployed commit (upgraded or newly added)."""
		packages = []
		for row in self.apps_config:
			if row.app_name and not (row.pin_commit and row.resolved_commit):
				package = row.app_package or frappe.db.get_value("Apps", row.app_name, "scrubbed_name")
				if package:
					packages.append(package)
		return packages

	def _run_build(self, extra_vars: dict, secrets: list[str]) -> dict:
		return run_playbook(
			server_name=self.server_name,
			playbook_path="build_custom_image.yml",
			extra_vars=extra_vars,
			secrets=secrets,
			timeout=60 * 60,
		)

	def build_custom_image(self):
		started = frappe.utils.now_datetime()
		try:
			self.build_status = "Building"
			self.build_log = ""
			self.incremental_note = ""
			self.build_mode = "Incremental" if self.previous_image else "Full"
			report = self.run_compatibility_check()
			if not report["ok"]:
				raise frappe.ValidationError(
					_("Compatibility check failed:") + "\n" + "\n".join(report["errors"])
				)
			self.image_tag = self._new_image_tag()
			self.frappe_docker_ref = sources.get_version(self.frappe_version).frappe_docker_ref
			self.save(ignore_permissions=True)
			frappe.db.commit()

			extra_vars, secrets = self.get_build_vars()
			result = None
			if self.build_mode == "Incremental":
				changed = self._changed_packages()
				result = self._run_build(
					{**extra_vars, "previous_image": self.previous_image, "changed_apps": ",".join(changed)},
					secrets,
				)
				if result.get("status") != "success":
					# Never fatal: fall back to the full build, which is always correct.
					reason = incremental.failure_reason(redact(failure_message(result), secrets))
					self.build_mode = "Full"
					self.incremental_note = _(
						"Incremental build not used: {0}. A full build was run."
					).format(reason)
					self.db_set({"build_mode": "Full", "incremental_note": self.incremental_note})
					frappe.db.commit()
					result = None
			if result is None:
				result = self._run_build(extra_vars, secrets)
			if result.get("status") != "success":
				raise Exception(redact(failure_message(result), secrets))

			self._apply_manifest(result)
			self.build_status = "Built"
			self.built_at = frappe.utils.now_datetime()
			self.build_duration = int((self.built_at - started).total_seconds())
			self.save(ignore_permissions=True)
			frappe.db.commit()
			self._update_linked_sites("Built")
			self._send_build_notification("success", _("Image {0} built successfully").format(self.image_tag))
			self._send_email_notification("success")

		except Exception as e:
			message = redact(str(e))
			frappe.db.rollback()
			self.reload()
			self.build_status = "Failed"
			self.build_log = message[:10000]
			self.build_duration = int((frappe.utils.now_datetime() - started).total_seconds())
			self.save(ignore_permissions=True)
			frappe.db.commit()
			self._update_linked_sites("Failed")
			frappe.log_error(message, _("Custom Image Build Failed"))
			self._send_build_notification("error", message)
			self._send_email_notification("error")
			raise

	def _apply_manifest(self, result: dict):
		"""Record the exact commits / versions reported by the built image."""
		manifests = extract_marker(result, "THINKNXG_MANIFEST")
		manifest = manifests[0] if manifests else None
		if isinstance(manifest, str):
			try:
				manifest = json.loads(manifest)
			except ValueError:
				manifest = None
		if not isinstance(manifest, dict):
			return
		by_package = {app.get("app"): app for app in manifest.get("apps", [])}
		frappe_entry = by_package.get("frappe")
		if frappe_entry:
			self.framework_commit = frappe_entry.get("commit") or self.framework_commit
		for row in self.apps_config:
			entry = by_package.get(
				row.app_package or frappe.db.get_value("Apps", row.app_name, "scrubbed_name")
			)
			if entry:
				row.resolved_commit = entry.get("commit") or row.resolved_commit
				row.installed_version = entry.get("version")
		self.build_log = sources.dumps(manifest)

	def _update_linked_sites(self, build_status: str):
		"""Move sites waiting for this image to the next state."""
		for site in frappe.get_all(
			"thinkNXG Site",
			filters={"custom_image": self.name, "status": ("in", ("Building", "Build Failed"))},
			pluck="name",
		):
			frappe.db.set_value(
				"thinkNXG Site",
				site,
				"status",
				"Ready To Deploy" if build_status == "Built" else "Build Failed",
			)
		frappe.db.commit()

	@frappe.whitelist()
	def enqueue_build_custom_image(self):
		"""Enqueue the build process for this Custom Image."""
		self.check_permission("write")
		if self.build_status in ("Queued", "Building"):
			frappe.throw(_("A build is already in progress for {0}.").format(self.name))
		self.db_set("build_status", "Queued")
		frappe.enqueue_doc(
			"Custom Image",
			self.name,
			"build_custom_image",
			queue="long",
			timeout=60 * 70,
			enqueue_after_commit=True,
		)
		return {"status": "queued", "message": _("Build process for {0} has been queued.").format(self.name)}

	def _send_build_notification(self, status: str, message: str):
		try:
			frappe.publish_realtime(
				event="custom_image_build_update",
				message={
					"custom_image": self.name,
					"status": status,
					"message": message,
					"build_status": self.build_status,
					"timestamp": frappe.utils.now_datetime(),
				},
				user=self.owner,
			)
			frappe.get_doc(
				{
					"doctype": "Notification Log",
					"subject": f"thinkNXG image build: {self.image_name}",
					"email_content": message,
					"for_user": self.owner,
					"type": "Alert",
					"document_type": "Custom Image",
					"document_name": self.name,
				}
			).insert(ignore_permissions=True)
		except Exception as e:
			frappe.log_error(f"Failed to send build notification: {e!s}", "Build Notification")

	def _send_email_notification(self, status: str):
		try:
			recipient = frappe.db.get_value("User", self.owner, "email")
			if not recipient or "@" not in recipient:
				return
			esc = frappe.utils.escape_html
			version_label = (
				frappe.db.get_value("App Version", self.frappe_version, "version") or self.frappe_version
			)
			if status == "success":
				subject = _("thinkNXG image built - {0}").format(self.image_name)
				message = f"""
				<h2>{_("Image build successful")}</h2>
				<p>{_("Your image {0} is ready to deploy.").format(f"<strong>{esc(self.image_name)}</strong>")}</p>
				<p><strong>{_("Image Tag")}:</strong> <code>{esc(self.image_tag or "")}</code></p>
				<p><strong>{_("Framework")}:</strong> {esc(self.framework_app)} ({esc(self._framework_ref())})</p>
				<p><strong>{_("Version")}:</strong> {esc(version_label)}</p>
				<p><strong>{_("Build Duration")}:</strong> {self.build_duration or 0}s</p>
				"""
			else:
				subject = _("thinkNXG image build failed - {0}").format(self.image_name)
				message = f"""
				<h2>{_("Image build failed")}</h2>
				<p><strong>{_("Image Name")}:</strong> {esc(self.image_name)}</p>
				<p><strong>{_("Server")}:</strong> {esc(self.server_name)}</p>
				<p>{_("Open the Custom Image and the Ansible Log for details.")}</p>
				"""
			frappe.sendmail(
				recipients=[recipient],
				subject=subject,
				message=message,
				reference_doctype="Custom Image",
				reference_name=self.name,
			)
		except Exception as e:
			frappe.log_error(f"Failed to send email notification: {e!s}", "Email Notification")


@frappe.whitelist()
def preview_apps_json(custom_image_name: str) -> dict[str, Any]:
	custom_image = frappe.get_doc("Custom Image", custom_image_name)
	custom_image.check_permission("read")
	return custom_image.preview_apps_json_for_form()


@frappe.whitelist()
def create_and_build_custom_image(
	server_name,
	apps,
	image_name,
	frappe_version=None,
	framework_app=None,
	framework_ref=None,
	custom_apps=None,
):
	"""Create a Custom Image for the installer and queue its build.

	``apps``: list of Apps document names (custom apps are registered first with
	``thinknxg_deploy.api.register_custom_app``). For backward compatibility,
	``custom_apps`` may still carry {name, githubUrl, branch, token} dicts.
	"""
	try:
		apps = frappe.parse_json(apps) if isinstance(apps, str) else (apps or [])
		custom_apps = frappe.parse_json(custom_apps) if isinstance(custom_apps, str) else (custom_apps or [])

		if not frappe.db.exists("Server", server_name):
			frappe.throw(_("Server {0} not found").format(server_name))
		server = frappe.get_doc("Server", server_name)
		server.check_permission("read")
		if server.verify_status != "Prepared":
			frappe.throw(_("Server must be in 'Prepared' status before building custom images"))

		custom_image = frappe.get_doc(
			{
				"doctype": "Custom Image",
				"server_name": server_name,
				"image_name": image_name,
				"frappe_version": frappe_version or sources.get_default_version_name(),
				"framework_app": framework_app or sources.get_default_framework_app(),
				"framework_ref": framework_ref or None,
				"build_status": "Draft",
			}
		)

		from thinknxg_deploy.api import register_app_source

		names = [_resolve_app_name(a) for a in apps]
		for custom_app in custom_apps:
			if isinstance(custom_app, dict) and custom_app.get("app_reference_id"):
				names.append(custom_app["app_reference_id"])
			elif isinstance(custom_app, dict) and custom_app.get("name"):
				names.append(
					register_app_source(
						app_name=custom_app["name"],
						repo_url=custom_app.get("githubUrl") or custom_app.get("repo_url"),
						ref=custom_app.get("branch") or "main",
						ref_type=custom_app.get("refType") or "Branch",
						token=custom_app.get("token"),
					)["app_reference_id"]
				)

		for name in dict.fromkeys(n for n in names if n):
			if frappe.db.get_value("Apps", name, "is_framework"):
				custom_image.framework_app = name
				continue
			custom_image.append("apps_config", {"app_name": name})

		custom_image.insert()
		result = custom_image.enqueue_build_custom_image()
		return {"status": "success", "message": result.get("message"), "custom_image_name": custom_image.name}

	except Exception as e:
		frappe.log_error(redact(frappe.get_traceback()), "thinkNXG: create custom image")
		return {"status": "error", "message": redact(str(e))}


def _resolve_app_name(value: str) -> str | None:
	"""Accept an Apps name or a package name (older installer payloads)."""
	if not value:
		return None
	if frappe.db.exists("Apps", value):
		return value
	return frappe.db.get_value(
		"Apps", {"scrubbed_name": value.lower(), "enabled": 1, "is_framework": 0}, "name"
	)


@frappe.whitelist()
def get_build_status(custom_image_name):
	try:
		custom_image = frappe.get_doc("Custom Image", custom_image_name)
		custom_image.check_permission("read")
		return {
			"status": custom_image.build_status,
			"build_duration": custom_image.build_duration or 0,
			"built_at": custom_image.built_at,
			"build_log": custom_image.build_log or "",
			"image_tag": custom_image.image_tag if custom_image.build_status == "Built" else None,
		}
	except Exception as e:
		return {"status": "error", "message": redact(str(e))}
