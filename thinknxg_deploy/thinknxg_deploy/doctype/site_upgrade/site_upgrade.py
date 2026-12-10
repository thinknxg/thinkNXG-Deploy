# Copyright (c) 2026, thinkNXG Technologies and contributors
# For license information, please see license.txt

"""Coordinated, backed-up upgrade of a deployed site.

Flow (runs in the background queue):
	1. Checking       resolve target refs, verify framework / app compatibility
	2. Backing Up     full bench backup copied to the host (optional, default on)
	3. Building Image new image; apps that are not upgraded stay pinned to the
	                  commit that is currently deployed
	4. Deploying /    switch containers to the new image, migrate, health check;
	   Migrating      automatic rollback (previous image + backup restore) on failure
"""

import frappe
from frappe import _
from frappe.model.document import Document

from thinknxg_deploy.stack.gitrepo import RepoValidationError, validate_ref
from thinknxg_deploy.stack.redact import redact
from thinknxg_deploy.thinknxg_deploy.utils import sources
from thinknxg_deploy.utils.ansible_runner import extract_marker, failure_message, run_playbook

RUNNING = ("Queued", "Checking", "Backing Up", "Building Image", "Deploying", "Migrating")


class SiteUpgrade(Document):
	def validate(self):
		site = frappe.get_doc("thinkNXG Site", self.site)
		if not frappe.has_permission("thinkNXG Site", "write", site):
			frappe.throw(_("Not permitted to upgrade {0}.").format(self.site), frappe.PermissionError)
		if site.docstatus != 1 or not (site.is_custom and site.custom_image):
			frappe.throw(_("Only submitted sites deployed from a thinkNXG custom image can be upgraded."))

		self.frappe_version = self.frappe_version or site.frappe_version
		target_major = sources.get_version(self.frappe_version).major
		current_major = frappe.db.get_value("App Version", site.frappe_version, "major")
		if current_major and target_major != current_major:
			if not self.allow_major_upgrade:
				frappe.throw(
					_("Changing from version {0} to {1} requires 'Allow Major Version Change'.").format(
						current_major, target_major
					)
				)
			if not self.take_backup:
				frappe.throw(_("A backup is mandatory for a major version change."))
			if target_major < current_major:
				frappe.throw(_("Downgrading to an older major version is not supported."))

		try:
			if self.framework_target_ref:
				self.framework_target_ref = validate_ref(self.framework_target_ref)
			for row in self.apps:
				if row.target_ref:
					row.target_ref = validate_ref(row.target_ref)
		except RepoValidationError as exc:
			frappe.throw(_(str(exc)))

		site_apps = {row.app_name: row for row in site.install_apps}
		for row in self.apps:
			current = site_apps.get(row.app_name)
			if current:
				row.current_ref = row.current_ref or current.ref
				row.current_commit = row.current_commit or current.resolved_commit
				row.current_version = row.current_version or current.installed_version
		if not self.take_backup and self.auto_rollback:
			self.auto_rollback = 0  # rollback needs the pre-upgrade backup

	# ------------------------------------------------------------------

	def _site(self):
		return frappe.get_doc("thinkNXG Site", self.site)

	def _old_image(self, site):
		return frappe.get_doc("Custom Image", site.custom_image)

	def _target_rows(self, site) -> list[dict]:
		rows = []
		upgrade_rows = {row.app_name: row for row in self.apps}
		for current in site.install_apps:
			row = upgrade_rows.get(current.app_name)
			if row and row.upgrade:
				rows.append(
					{
						"app_name": current.app_name,
						"ref": row.target_ref or current.ref,
						"ref_type": row.target_ref_type if row.target_ref else current.ref_type,
						"pin_commit": 0,
						"resolved_commit": None,
					}
				)
			else:
				if not current.resolved_commit:
					frappe.throw(
						_(
							"The deployed commit of {0} is unknown, so it cannot be kept unchanged. Upgrade it as well or refresh the site's versions first."
						).format(current.app_name)
					)
				rows.append(
					{
						"app_name": current.app_name,
						"ref": current.ref,
						"ref_type": current.ref_type,
						"pin_commit": 1,
						"resolved_commit": current.resolved_commit,
					}
				)
		for row in self.apps:  # apps added by this upgrade
			if row.upgrade and row.app_name not in {r["app_name"] for r in rows}:
				rows.append(
					{
						"app_name": row.app_name,
						"ref": row.target_ref,
						"ref_type": row.target_ref_type,
						"pin_commit": 0,
						"resolved_commit": None,
					}
				)
		return rows

	def _new_image_doc(self, site):
		old = self._old_image(site)
		image = frappe.get_doc(
			{
				"doctype": "Custom Image",
				"server_name": site.server_name,
				"image_name": old.image_name,
				"frappe_version": self.frappe_version,
				"framework_app": old.framework_app,
				"framework_ref": (self.framework_target_ref or old.framework_ref)
				if self.include_framework
				else old.framework_ref,
				"framework_commit": None if self.include_framework else old.framework_commit,
				"framework_pin_commit": 0 if self.include_framework else 1,
				"build_status": "Draft",
			}
		)
		if not self.include_framework and not old.framework_commit:
			frappe.throw(_("The deployed framework commit is unknown; include the framework in the upgrade."))
		for row in self._target_rows(site):
			image.append("apps_config", row)
		if self._can_build_incrementally(site, old):
			image.previous_image = old.image_tag
		return image

	def _can_build_incrementally(self, site, old) -> bool:
		"""An incremental build reuses the current image's framework, Python
		environment and runtime base, so it is only offered when those stay."""
		return bool(
			self.fast_build
			and not self.include_framework
			and self.frappe_version == site.frappe_version
			and old.build_status == "Built"
			and old.image_tag
			and old.server_name == site.server_name
		)

	@frappe.whitelist()
	def run_checks(self) -> dict:
		"""Pre-flight: resolve target refs and validate compatibility (no changes made)."""
		self.check_permission("write")
		site = self._site()
		image = self._new_image_doc(site)
		image.validate()
		report = image.run_compatibility_check()
		by_name = {row.app_name: row for row in image.apps_config}
		targets = {a["name"]: a for a in report.get("apps", [])}
		for row in self.apps:
			built = by_name.get(row.app_name)
			if built:
				row.target_commit = built.resolved_commit
				row.target_version = (targets.get(row.app_name) or {}).get("version")
		self.compatibility_report = sources.dumps(report)
		self.save()
		return report

	@frappe.whitelist()
	def start(self):
		self.check_permission("write")
		if self.status in RUNNING:
			frappe.throw(_("This upgrade is already running."))
		if self.status in ("Completed",):
			frappe.throw(_("This upgrade has already completed. Create a new upgrade."))
		running = frappe.db.exists(
			"Site Upgrade", {"site": self.site, "status": ("in", RUNNING), "name": ("!=", self.name)}
		)
		if running:
			frappe.throw(_("Upgrade {0} is already running for this site.").format(running))
		self.db_set({"status": "Queued", "upgrade_log": ""})
		frappe.enqueue_doc(
			"Site Upgrade", self.name, "execute", queue="long", timeout=60 * 150, enqueue_after_commit=True
		)
		return {"status": "queued"}

	def _log(self, message: str, status: str | None = None):
		line = f"[{frappe.utils.now_datetime():%Y-%m-%d %H:%M:%S}] {redact(message)}"
		values = {"upgrade_log": ((self.upgrade_log or "") + line + "\n")[-60000:]}
		if status:
			values["status"] = status
		self.db_set(values)
		frappe.db.commit()
		frappe.publish_realtime(
			"site_upgrade_progress",
			{"upgrade": self.name, "site": self.site, "status": self.status, "message": redact(message)},
			user=self.owner,
		)

	def execute(self):
		site = self._site()
		old_image = self._old_image(site)
		self.db_set({"started_at": frappe.utils.now_datetime(), "from_image": old_image.image_tag})
		backup = {}
		try:
			self._log(_("Running compatibility checks"), "Checking")
			image = self._new_image_doc(site)
			image.insert(ignore_permissions=True)
			report = image.run_compatibility_check()
			self.db_set({"compatibility_report": sources.dumps(report), "new_custom_image": image.name})
			if not report["ok"]:
				raise frappe.ValidationError(
					_("Compatibility check failed:") + "\n" + "\n".join(report["errors"])
				)
			for warning in report.get("warnings", []):
				self._log(_("Warning: {0}").format(warning))
			image.save(ignore_permissions=True)
			frappe.db.commit()

			if self.take_backup:
				self._log(_("Taking backup"), "Backing Up")
				backup = site.take_backup()
				self.db_set("backup_path", backup.get("host_path"))
				self._log(_("Backup stored at {0}").format(backup.get("host_path")))

			if image.previous_image:
				self._log(
					_("Building image (fast build on {0})").format(image.previous_image), "Building Image"
				)
			else:
				self._log(_("Building image (full build)"), "Building Image")
			image.reload()
			image.build_custom_image()
			image.reload()
			if image.incremental_note:
				self._log(image.incremental_note)
			self.db_set("to_image", image.image_tag)

			self._log(_("Switching to {0} and migrating").format(image.image_tag), "Migrating")
			site.db_set("status", "Upgrading")
			stack = site.get_stack_vars(docker_image=image.image_tag)
			stack.pop("docker_image")
			version = sources.get_version(self.frappe_version)
			stack.update(
				{
					"frappe_version_label": version.version,
					"mariadb_image": version.mariadb_image or stack["mariadb_image"],
					"redis_image": version.redis_image or stack["redis_image"],
					"new_image": image.image_tag,
					"old_image": old_image.image_tag,
					"backup_container_path": backup.get("container_path") or "",
					"auto_rollback": bool(self.auto_rollback and backup),
					"db_username": site.db_username or "root",
					"db_password": site.get_password("db_password"),
				}
			)
			result = run_playbook(
				server_name=site.server_name,
				playbook_path="upgrade_site.yml",
				extra_vars=stack,
				secrets=site._secrets(),
				timeout=60 * 60,
			)
			outcome = (extract_marker(result, "THINKNXG_UPGRADE") or [{}])[-1]
			if result.get("status") != "success":
				if isinstance(outcome, dict) and outcome.get("result") == "rolled_back":
					self._finish_rolled_back(site, outcome)
					return
				raise Exception(redact(failure_message(result), site._secrets()))

			self._finish_success(site, old_image, image)
		except Exception as exc:
			frappe.db.rollback()
			self.reload()
			self._log(_("Upgrade failed: {0}").format(redact(str(exc))), "Failed")
			self.db_set("finished_at", frappe.utils.now_datetime())
			current = frappe.db.get_value("thinkNXG Site", self.site, "status")
			if current == "Upgrading":
				frappe.db.set_value("thinkNXG Site", self.site, "status", "Failed")
			else:
				frappe.db.set_value("thinkNXG Site", self.site, "status", "Deployed")
			frappe.db.commit()
			frappe.log_error(redact(frappe.get_traceback()), _("Site upgrade failed"))

	def _finish_success(self, site, old_image, image):
		site.reload()
		site.previous_custom_image = old_image.name
		site.custom_image = image.name
		site.frappe_version = image.frappe_version
		site.set("install_apps", [])
		for row in image.apps_config:
			site.append(
				"install_apps",
				{
					"app_name": row.app_name,
					"ref_type": row.ref_type,
					"ref": row.ref,
					"resolved_commit": row.resolved_commit,
					"installed_version": row.installed_version,
				},
			)
		site.status = "Deployed"
		site.updates_available = 0
		site.last_upgrade = self.name
		site.save(ignore_permissions=True)
		self._log(_("Upgrade completed"), "Completed")
		self.db_set("finished_at", frappe.utils.now_datetime())
		frappe.db.commit()
		try:
			site.refresh_installed_versions()
		except Exception:
			frappe.log_error(redact(frappe.get_traceback()), "Refresh versions after upgrade")

	def _finish_rolled_back(self, site, outcome: dict):
		self._log(
			_("Upgrade failed at '{0}'. Rolled back to {1} and restored the backup. Error: {2}").format(
				outcome.get("failed_task"), outcome.get("image"), outcome.get("error")
			),
			"Rolled Back",
		)
		self.db_set("finished_at", frappe.utils.now_datetime())
		frappe.db.set_value("thinkNXG Site", self.site, "status", "Deployed")
		frappe.db.commit()

	@frappe.whitelist()
	def rollback(self):
		"""Return a completed upgrade to the previous image and restore its backup."""
		self.check_permission("write")
		if self.status != "Completed" or not self.from_image or not self.backup_path:
			frappe.throw(_("Only completed upgrades with a backup can be rolled back."))
		frappe.enqueue_doc(
			"Site Upgrade",
			self.name,
			"execute_rollback",
			queue="long",
			timeout=60 * 60,
			enqueue_after_commit=True,
		)
		self.db_set("status", "Queued")
		return {"status": "queued"}

	def execute_rollback(self):
		site = self._site()
		previous = site.previous_custom_image
		try:
			backup_id = self.backup_path.rstrip("/").split("/")[-1]
			stack = site.get_stack_vars(docker_image=self.from_image)
			stack.update(
				{
					"old_image": self.from_image,
					"backup_container_path": f"/home/frappe/frappe-bench/sites/thinknxg-backups/{backup_id}",
					"db_username": site.db_username or "root",
					"db_password": site.get_password("db_password"),
				}
			)
			self._log(_("Rolling back to {0}").format(self.from_image), "Deploying")
			result = run_playbook(
				server_name=site.server_name,
				playbook_path="rollback_site.yml",
				extra_vars=stack,
				secrets=site._secrets(),
				timeout=60 * 45,
			)
			if result.get("status") != "success":
				raise Exception(redact(failure_message(result), site._secrets()))
			if previous:
				site.reload()
				site.custom_image, site.previous_custom_image = previous, site.custom_image
				site._sync_from_custom_image()
				site.status = "Deployed"
				site.save(ignore_permissions=True)
			self._log(_("Rolled back"), "Rolled Back")
		except Exception as exc:
			self._log(_("Rollback failed: {0}").format(redact(str(exc))), "Failed")
			frappe.log_error(redact(frappe.get_traceback()), _("Site rollback failed"))
