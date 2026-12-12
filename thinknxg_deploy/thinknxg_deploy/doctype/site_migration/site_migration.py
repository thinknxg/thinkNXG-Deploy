# Copyright (c) 2026, thinkNXG Technologies and contributors
# For license information, please see license.txt

"""Move an imported site onto a thinkNXG-built stack ("Migrate to thinkNXG Deploy").

Two phases, both in the background queue:

1. Prepare (no downtime). Pre-check, build an image that contains exactly the
   commits the old site runs, create the new site and start its stack with the
   web frontend held back (so the domain is not routed to it yet).
2. Cut over (short downtime). Old site into maintenance mode, backup, restore
   into the new site, compare record counts, stop the old site, start the new
   frontend. If anything fails before the new frontend starts, the old site is
   put back in service.

Nothing on the old site is deleted: it stays stopped, with its data, as the way
back (``roll_back``).
"""

import time

import frappe
from frappe import _
from frappe.model.document import Document

from thinknxg_deploy.stack import site_migration as plan_lib
from thinknxg_deploy.stack.redact import redact
from thinknxg_deploy.utils.ansible_runner import extract_marker, failure_message, run_playbook

RUNNING = ("Preparing", "Cutting Over")


class SiteMigration(Document):
	# ------------------------------------------------------------------
	# validation
	# ------------------------------------------------------------------
	def validate(self):
		imported = frappe.get_doc("Imported Site", self.imported_site)
		if not frappe.has_permission("Imported Site", "write", imported):
			frappe.throw(
				_("Not permitted to migrate {0}.").format(imported.site_name), frappe.PermissionError
			)
		self.server = imported.server
		self.site_name = imported.site_name
		self.final_domain = (self.final_domain or imported.site_name or "").strip().lower()
		if not plan_lib.is_domain(self.final_domain):
			frappe.throw(_("The domain must be a plain domain name, e.g. erp.example.com"))
		if not self.bench_name:
			taken = set(frappe.get_all("thinkNXG Site", pluck="bench_name"))
			self.bench_name = plan_lib.suggest_bench_name(self.final_domain, taken)
		if not plan_lib.BENCH_NAME_RE.match(self.bench_name):
			frappe.throw(_("Bench name may only contain letters, digits, dashes and underscores."))
		if self.is_new():
			self._check_unused(imported)

	def _check_unused(self, imported):
		busy = frappe.db.exists(
			"Site Migration",
			{"imported_site": self.imported_site, "status": ["in", [*RUNNING, "Ready To Cut Over"]]},
		)
		if busy:
			frappe.throw(_("{0} is already being migrated ({1}).").format(imported.site_name, busy))
		if frappe.db.exists("thinkNXG Site", {"site_url": self.final_domain, "docstatus": ["<", 2]}):
			frappe.throw(_("A thinkNXG site already uses the domain {0}.").format(self.final_domain))
		if frappe.db.exists("thinkNXG Site", {"bench_name": self.bench_name, "docstatus": ["<", 2]}):
			frappe.throw(_("A thinkNXG site already uses the bench name {0}.").format(self.bench_name))

	# ------------------------------------------------------------------
	# helpers
	# ------------------------------------------------------------------
	def _imported(self) -> dict:
		doc = frappe.get_doc("Imported Site", self.imported_site)
		return {
			"doc": doc,
			"site_apps_known": doc.site_apps_known,
			"framework_version": doc.framework_version,
			"apps": [
				{
					"app": row.app,
					"version": row.version,
					"branch": row.branch,
					"commit": row.commit,
					"repo_url": row.repo_url,
					"installed_on_site": row.installed_on_site,
				}
				for row in doc.apps
			],
		}

	def build_plan(self) -> dict:
		data = self._imported()
		catalog = frappe.get_all(
			"Apps",
			fields=["name", "scrubbed_name", "repo_url", "branch", "is_framework"],
			filters={"repo_url": ["is", "set"]},
		)
		versions = frappe.get_all("App Version", fields=["name", "major", "enabled"])
		return plan_lib.plan(data, catalog, versions, accept_local_changes=bool(self.accept_local_changes))

	def _log(self, message: str, status: str | None = None):
		line = f"[{frappe.utils.now_datetime():%Y-%m-%d %H:%M:%S}] {redact(message)}"
		values = {"migration_log": ((self.migration_log or "") + line + "\n")[-60000:]}
		if status:
			values["status"] = status
		self.db_set(values)
		frappe.db.commit()
		frappe.publish_realtime(
			"site_migration_progress",
			{"migration": self.name, "status": self.status, "message": redact(message)},
			user=self.owner,
		)

	def _secrets(self) -> list[str]:
		out = []
		if self.new_site:
			site = frappe.get_doc("thinkNXG Site", self.new_site)
			out = [x for x in site._secrets() if x]
		return out

	def _run(self, playbook: str, extra: dict, *, timeout: int = 60 * 30, secrets=None) -> dict:
		result = run_playbook(
			server_name=self.server,
			playbook_path=playbook,
			extra_vars=extra,
			secrets=secrets if secrets is not None else self._secrets(),
			timeout=timeout,
		)
		if result.get("status") != "success":
			raise Exception(f"{playbook}: {redact(failure_message(result), self._secrets())}")
		return result

	def _old_vars(self, **extra) -> dict:
		imported = frappe.get_doc("Imported Site", self.imported_site)
		return {
			"kind": "Docker" if imported.deployment == "Docker" else "Bench",
			"site_name": imported.site_name,
			"bench_path": imported.bench_path,
			"bench_owner": imported.bench_owner or "",
			"container": imported.container or "",
			"compose_project": imported.compose_project or "",
			**extra,
		}

	def _fail(self, phase: str, exc: Exception):
		frappe.db.rollback()
		message = redact(frappe.utils.cstr(exc), self._secrets())
		frappe.log_error(redact(frappe.get_traceback(), self._secrets()), _("Site migration failed"))
		self.db_set({"phase": phase, "finished_at": frappe.utils.now_datetime()})
		self._log(_("Failed during {0}: {1}").format(phase, message), "Failed")

	# ------------------------------------------------------------------
	# pre-check
	# ------------------------------------------------------------------
	@frappe.whitelist()
	def run_checks(self) -> dict:
		self.check_permission("write")
		report = self.build_plan()
		server = frappe.db.get_value("Server", self.server, "verify_status")
		if server != "Prepared":
			report["errors"].append(_("The server must be verified and prepared (Docker, Traefik) first."))
			report["ok"] = False
		self.db_set("report", frappe.as_json(report))
		return report

	# ------------------------------------------------------------------
	# phase 1: prepare
	# ------------------------------------------------------------------
	@frappe.whitelist()
	def start_prepare(self) -> dict:
		self.check_permission("write")
		if self.status not in ("Draft", "Failed", "Rolled Back"):
			frappe.throw(_("This migration is already {0}.").format(self.status))
		report = self.run_checks()
		if not report["ok"]:
			frappe.throw(
				"<br>".join(frappe.utils.escape_html(e) for e in report["errors"]), title=_("Cannot migrate")
			)
		self.db_set({"status": "Preparing", "phase": "", "migration_log": "", "finished_at": None})
		frappe.enqueue_doc(
			"Site Migration", self.name, "prepare", queue="long", timeout=60 * 150, enqueue_after_commit=True
		)
		return {"status": "queued"}

	def prepare(self):
		self.db_set("started_at", frappe.utils.now_datetime())
		phase = "pre-check"
		try:
			report = self.build_plan()
			if not report["ok"]:
				raise Exception("\n".join(report["errors"]))
			for warning in report["warnings"]:
				self._log(_("Note: {0}").format(warning))

			phase = "image build"
			image = self._ensure_image(report)
			phase = "creating the new site"
			site = self._ensure_site(report, image)
			phase = "starting the new stack"
			self._start_stack(site)
			phase = "checking the new site"
			self._run(
				"migrate_new_site.yml",
				{
					"action": "verify",
					"bench_name": site.bench_name,
					"site_url": site.site_url,
					"backup_id": "0",
					"wait_retries": 90,
				},
				timeout=60 * 25,
			)
			self._log(
				_("The new site is ready on this server. The domain still points to the old site."),
				"Ready To Cut Over",
			)
		except Exception as exc:
			self._fail(phase, exc)

	def _ensure_image(self, report: dict):
		if (
			self.custom_image
			and frappe.db.get_value("Custom Image", self.custom_image, "build_status") == "Built"
		):
			self._log(_("Using the image {0} built earlier").format(self.custom_image))
			return frappe.get_doc("Custom Image", self.custom_image)
		if self.custom_image and frappe.db.exists("Custom Image", self.custom_image):
			image = frappe.get_doc("Custom Image", self.custom_image)
			self._log(_("Building the image {0} again").format(image.name))
			frappe.db.commit()
			image.build_custom_image()
			image.reload()
			if image.build_status != "Built":
				raise Exception(_("The image {0} could not be built.").format(image.name))
			return image
		framework = report["framework"]
		image = frappe.get_doc(
			{
				"doctype": "Custom Image",
				"server_name": self.server,
				"image_name": f"migrate-{self.bench_name}"[:60],
				"frappe_version": report["version"],
				"framework_app": framework["app"],
				"framework_ref": framework["ref"] or None,
				"framework_commit": framework["commit"],
				"framework_pin_commit": 1,
				"build_status": "Draft",
			}
		)
		for row in plan_lib.image_rows(report):
			image.append("apps_config", row)
		image.insert(ignore_permissions=True)
		self.db_set("custom_image", image.name)
		self._log(
			_("Building an image with the same code as the old site ({0} apps)").format(len(report["apps"]))
		)
		frappe.db.commit()
		image.build_custom_image()
		image.reload()
		if image.build_status != "Built":
			raise Exception(_("The image {0} could not be built.").format(image.name))
		self._log(_("Image {0} built").format(image.image_tag))
		return image

	def _ensure_site(self, report: dict, image):
		if self.new_site and frappe.db.exists("thinkNXG Site", self.new_site):
			return frappe.get_doc("thinkNXG Site", self.new_site)
		site = frappe.get_doc(
			{
				"doctype": "thinkNXG Site",
				"server_name": self.server,
				"bench_name": self.bench_name,
				"site_url": self.final_domain,
				"frappe_version": report["version"],
				"framework_app": report["framework"]["app"],
				"is_custom": 1,
				"custom_image": image.name,
				"ssl_enabled": 1 if self.ssl_enabled else 0,
			}
		)
		site.insert(ignore_permissions=True)
		site.submit()
		site.reload()
		self.db_set("new_site", site.name)
		self._log(_("Created the new site {0} for {1}").format(site.name, self.final_domain))
		frappe.db.commit()
		return site

	def _start_stack(self, site):
		site.reload()
		vars = site.get_deployment_vars()
		site.db_set("status", "Deploying")
		self._run("prepare_repo.yml", {"bench_name": site.bench_name, "site_url": site.site_url})
		self._run("render_pwd.yml", {"bench_name": site.bench_name, "site_url": site.site_url, **vars})
		self._run(
			"compose_up.yml",
			{"bench_name": site.bench_name, "site_url": site.site_url, "hold_frontend": True},
			timeout=60 * 40,
		)
		site.db_set("status", "Ready To Deploy")
		self._log(_("The new stack is running without its web frontend, so no traffic reaches it yet"))

	# ------------------------------------------------------------------
	# phase 2: cut over
	# ------------------------------------------------------------------
	@frappe.whitelist()
	def start_cutover(self) -> dict:
		self.check_permission("write")
		if self.status != "Ready To Cut Over":
			frappe.throw(_("Prepare the migration first."))
		self.db_set("status", "Cutting Over")
		frappe.enqueue_doc(
			"Site Migration", self.name, "cutover", queue="long", timeout=60 * 150, enqueue_after_commit=True
		)
		return {"status": "queued"}

	def cutover(self):
		site = frappe.get_doc("thinkNXG Site", self.new_site)
		backup_id = str(int(time.time()))
		dest = f"/home/{site.bench_name}/migration/{backup_id}"
		new = {
			"bench_name": site.bench_name,
			"site_url": site.site_url,
			"backup_id": backup_id,
			"dest_dir": dest,
		}
		old_stopped = False
		manual_stop = False
		phase = "backup"
		try:
			self._log(_("Putting the old site in maintenance mode and backing it up"))
			result = self._run(
				"migrate_old_site.yml",
				self._old_vars(action="backup", backup_id=backup_id, dest_dir=dest),
				timeout=60 * 90,
			)
			self.db_set("backup_id", backup_id)
			payload = (extract_marker(result, "THINKNXG_MIGRATE_BACKUP") or [{}])[-1]
			old_counts = plan_lib.parse_counts("\n".join(payload.get("counts", [])))
			self._log(_("Backup taken: {0}").format(", ".join(payload.get("files", []))))

			phase = "restore"
			self._log(_("Restoring the backup into the new site"))
			result = self._run(
				"migrate_new_site.yml",
				{
					**new,
					"action": "restore",
					"db_username": site.db_username or "root",
					"db_password": site.get_password("db_password"),
				},
				timeout=60 * 90,
			)
			new_payload = (extract_marker(result, "THINKNXG_MIGRATE_NEW") or [{}])[-1]
			new_counts = plan_lib.parse_counts("\n".join(new_payload.get("counts", [])))
			problems = plan_lib.compare_counts(old_counts, new_counts)
			if problems:
				raise Exception(
					_("The restored site differs from the old one: {0}").format("; ".join(problems))
				)
			self._log(
				_("Restore verified: {0}").format(
					", ".join(f"{k} {v}" for k, v in sorted(new_counts.items()))
				)
			)

			phase = "switching traffic"
			self._log(_("Stopping the old site"))
			stopped = self._run("migrate_old_site.yml", self._old_vars(action="stop"))
			old_stopped = True
			for note in extract_marker(stopped, "THINKNXG_MIGRATE_NOTE"):
				if isinstance(note, dict) and note.get("text"):
					manual_stop = True
					self._log(_("Note: {0}").format(note["text"]))
			self._log(_("Starting the web frontend of the new site"))
			self._run("migrate_new_site.yml", {**new, "action": "cutover"})
			site.db_set("status", "Deployed")
			self._finish(manual_stop)
		except Exception as exc:
			self._fail(phase, exc)
			self._restore_old_service(old_stopped, site)

	def _restore_old_service(self, old_stopped: bool, site):
		"""Put the old site back in service after a failed cut-over."""
		try:
			if old_stopped:
				self._run("migrate_old_site.yml", self._old_vars(action="start"))
			self._run("migrate_old_site.yml", self._old_vars(action="maintenance_off"))
			self._log(_("The old site is back in service. Fix the problem and cut over again."))
			self.db_set("status", "Ready To Cut Over" if self._stack_ready() else "Failed")
		except Exception as exc:
			self._log(
				_(
					"The old site could not be put back in service automatically: {0}. Turn off maintenance mode on it by hand."
				).format(redact(str(exc)))
			)

	def _stack_ready(self) -> bool:
		return bool(self.new_site)

	def _finish(self, manual_stop: bool = False):
		imported = frappe.get_doc("Imported Site", self.imported_site)
		imported.db_set({"status": "Stopped", "migrated_to": self.new_site})
		imported.add_comment(
			"Info",
			_("Migrated to thinkNXG site {0} ({1}). The old bench is stopped, not deleted.").format(
				self.new_site, self.name
			),
		)
		self.db_set({"finished_at": frappe.utils.now_datetime()})
		old_state = (
			_(
				"The old site is in maintenance mode; stop its services yourself (see the note above) and keep it as the way back."
			)
			if manual_stop
			else _("The old bench is stopped and kept as the way back.")
		)
		self._log(
			_(
				"Done. {0} is served by thinkNXG site {1}. Sign in with the old site's users: the administrator password is the old one. {2}"
			).format(self.final_domain, self.new_site, old_state),
			"Completed",
		)

	# ------------------------------------------------------------------
	# way back
	# ------------------------------------------------------------------
	@frappe.whitelist()
	def roll_back(self) -> dict:
		self.check_permission("write")
		if self.status != "Completed":
			frappe.throw(_("Only a completed migration can be rolled back."))
		self.db_set("status", "Cutting Over")
		frappe.enqueue_doc(
			"Site Migration",
			self.name,
			"execute_roll_back",
			queue="long",
			timeout=60 * 30,
			enqueue_after_commit=True,
		)
		return {"status": "queued"}

	def execute_roll_back(self):
		site = frappe.get_doc("thinkNXG Site", self.new_site)
		try:
			self._log(_("Rolling back: stopping the new site and starting the old one"))
			self._run("stop_all_containers.yml", {"bench_name": site.bench_name, "site_url": site.site_url})
			site.db_set("status", "Stopped")
			self._run("migrate_old_site.yml", self._old_vars(action="start"))
			self._run("migrate_old_site.yml", self._old_vars(action="maintenance_off"))
			self._log(
				_(
					"The old site is serving again. Changes made on the new site after the cut-over were not copied back."
				),
				"Rolled Back",
			)
		except Exception as exc:
			self._fail("rolling back", exc)


@frappe.whitelist()
def check_migration(imported_site: str, accept_local_changes: int = 0) -> dict:
	"""Pre-check report and suggested names, before a migration record exists."""
	imported = frappe.get_doc("Imported Site", imported_site)
	imported.check_permission("write")
	doc = frappe.new_doc("Site Migration")
	doc.imported_site = imported_site
	doc.accept_local_changes = int(accept_local_changes)
	report = doc.build_plan()
	if frappe.db.get_value("Server", imported.server, "verify_status") != "Prepared":
		report["errors"].append(_("The server must be verified and prepared (Docker, Traefik) first."))
		report["ok"] = False
	taken = set(frappe.get_all("thinkNXG Site", pluck="bench_name"))
	report["suggested_bench"] = plan_lib.suggest_bench_name(imported.site_name, taken)
	report["domain"] = imported.site_name
	report["checklist"] = [
		_(
			"Settings in the old site_config.json (mail, custom keys) are not carried over; check them afterwards."
		),
		_(
			"Cron jobs, backups and other things set up outside the bench on the old server are not carried over."
		),
		_("Files kept outside the site folder (for example mounted volumes) are not copied."),
		_(
			"Integrations that call the old address directly (webhooks, payment gateways) keep working only if the domain stays the same."
		),
		_("The site is unavailable (maintenance mode) while it is backed up and restored."),
	]
	return report


@frappe.whitelist()
def create_migration(
	imported_site: str,
	final_domain: str,
	bench_name: str,
	ssl_enabled: int = 0,
	accept_local_changes: int = 0,
) -> dict:
	imported = frappe.get_doc("Imported Site", imported_site)
	imported.check_permission("write")
	doc = frappe.get_doc(
		{
			"doctype": "Site Migration",
			"imported_site": imported_site,
			"final_domain": final_domain,
			"bench_name": bench_name,
			"ssl_enabled": int(ssl_enabled),
			"accept_local_changes": int(accept_local_changes),
		}
	)
	doc.insert()
	doc.start_prepare()
	return {"name": doc.name}
