# Copyright (c) 2026, thinkNXG Technologies and Contributors
# See license.txt

import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, now_datetime

from thinknxg_deploy import api
from thinknxg_deploy.thinknxg_deploy.doctype.deployment_run import deployment_run as runs
from thinknxg_deploy.thinknxg_deploy.doctype.thinknxg_site.thinknxg_site import thinkNXGSite

SECRET = "S3cretPassw0rd"


def marker(name, payload):
	msg = f"{name} {json.dumps(payload)}"
	return {
		"status": "success",
		"data": {"raw_json": {"plays": [{"tasks": [{"hosts": {"h": {"msg": msg}}}]}]}},
	}


GOOD_PROBE = {
	"repo_dir": True,
	"pwd_file": True,
	"services_running": sorted(runs.REQUIRED_SERVICES | {"frontend"}),
	"site_dir": True,
	"installed_apps": ["frappe", "erpnext", "thinknxg_rental"],
	"create_site": {"state": "exited", "exit_code": 0},
}


class TestDeploymentRun(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.name = "DR-1"
		frappe.db.delete("Deployment Run", {"site": self.name})
		frappe.db.delete("thinkNXG Site", {"name": self.name})
		server = frappe.get_all("Server", pluck="name", limit=1)[0]
		doc = frappe.get_doc(
			{
				"doctype": "thinkNXG Site",
				"bench_name": "drone",
				"site_url": "dr.kreatao.com",
				"server_name": server,
				"status": "Not Deployed",
			}
		)
		doc.name = self.name
		doc.db_insert()
		frappe.db.commit()

		self.calls: list[str] = []
		self.probe = dict(GOOD_PROBE)
		self.create_site = {
			"state": "exited",
			"exit_code": 0,
			"log": "Installing erpnext\nthinkNXG site created",
		}
		self.modules = {"erpnext": ["Accounts"], "thinknxg_rental": ["Rental"]}
		self.fail = {}  # playbook -> failure message

		def fake(**kw):
			pb = kw["playbook_path"]
			self.calls.append(pb)
			if pb in self.fail:
				return {"status": "failed", "data": {"raw_json": {}}, "message": self.fail[pb]}
			if pb == "check_image_modules.yml":
				return marker("THINKNXG_MODULES", self.modules)
			if pb == "deploy_verify.yml":
				return marker("THINKNXG_VERIFY", self.probe)
			if pb == "install_apps_status.yml":
				return marker("THINKNXG_INSTALL", self.create_site)
			if pb == "install_missing_apps.yml":
				return marker(
					"THINKNXG_APPS",
					{"ok": True, "installed_now": [], "already": ["erpnext"], "failed": "", "log": ""},
				)
			return {"status": "success", "data": {"raw_json": {}}}

		for target, value in ((runs, "run_playbook"),):
			p = patch.object(target, value, fake)
			p.start()
			self.addCleanup(p.stop)
		for attr, val in (
			("get_docker_image", lambda self: "img:1"),
			("get_install_order", lambda self: ["erpnext", "thinknxg_rental"]),
			("get_deployment_vars", lambda self: {}),
			("validate_server", lambda self: None),
			("_secrets", lambda self: [SECRET]),
			("_submit_when_deployed", lambda self: None),
		):
			p = patch.object(thinkNXGSite, attr, val)
			p.start()
			self.addCleanup(p.stop)
		p = patch.object(frappe, "enqueue_doc", lambda *a, **k: None)
		p.start()
		self.addCleanup(p.stop)
		self.queued = []
		p = patch.object(runs, "_enqueue", lambda name: self.queued.append(name))
		p.start()
		self.addCleanup(p.stop)
		self.addCleanup(self.cleanup)

	def cleanup(self):
		frappe.set_user("Administrator")
		frappe.db.delete("Deployment Run", {"site": self.name})
		frappe.db.delete("thinkNXG Site", {"name": self.name})
		frappe.db.delete("Notification Log", {"document_type": "Deployment Run"})
		frappe.db.commit()

	# helpers
	def site_status(self):
		return frappe.db.get_value("thinkNXG Site", self.name, "status")

	def prepare(self):
		return frappe.get_doc("thinkNXG Site", self.name).prepare_for_deployment()

	def deploy(self):
		out = frappe.get_doc("thinkNXG Site", self.name).deploy_site()
		self.assertEqual(out["status"], 200)
		self.assertEqual(self.queued[-1], out["run"])
		return runs.execute_run(out["run"], user="Administrator"), out["run"]

	def stages(self, run):
		return {s["key"]: s for s in runs.timeline(run)["stages"]}

	# tests
	def test_prepare_then_deploy_completes_every_stage(self):
		out = self.prepare()
		self.assertEqual(out["status"], 200)
		self.assertEqual(self.site_status(), "Ready To Deploy")
		result, run = self.deploy()
		self.assertEqual(result["status"], 200)
		t = runs.timeline(run)
		self.assertEqual(t["status"], "Completed")
		self.assertTrue(all(s["status"] == "Completed" for s in t["stages"]))
		self.assertEqual(t["last_successful_stage"], "finish")
		# the prepared run was continued: prepare_repo ran once, not twice
		self.assertEqual(self.calls.count("prepare_repo.yml"), 1)
		self.assertEqual(self.site_status(), "Deployed")

	def test_install_failure_pauses_with_a_clear_error_and_keeps_finished_stages(self):
		self.create_site = {
			"state": "exited",
			"exit_code": 1,
			"log": "Installing erpnext\nImportError: Can't connect to MySQL server on 'db'\n",
		}
		self.prepare()
		result, run = self.deploy()
		self.assertEqual(result["status"], 500)
		t = runs.timeline(run)
		self.assertEqual(t["status"], "Paused")
		self.assertEqual(t["error"]["app"], "erpnext")
		self.assertEqual(t["error"]["stage"], "Site creation and app installation")
		self.assertIn("database", t["error"]["title"].lower())
		self.assertIn("Retry", t["actions"])
		st = self.stages(run)
		self.assertEqual(st["start"]["status"], "Completed")
		self.assertEqual(st["install"]["status"], "Failed")
		self.assertEqual(st["health"]["status"], "Pending")
		self.assertEqual(self.site_status(), "Failed")
		self.assertTrue(
			frappe.db.exists("Notification Log", {"document_type": "Deployment Run", "document_name": run})
		)

	def test_module_name_clash_is_named_and_not_retryable(self):
		self.create_site = {
			"state": "exited",
			"exit_code": 1,
			"log": "Installing erpnext\nImportError: Module import failed for Subcontracting Receipt Supplied Item\n",
		}
		self.modules = {"erpnext": ["Subcontracting"], "thinknxg_rental": ["Subcontracting", "Rental"]}
		# the scan at validation also catches it before anything is started
		out = self.prepare()
		self.assertEqual(out["status"], 500)
		run = frappe.get_all("Deployment Run", {"site": self.name}, pluck="name")[0]
		t = runs.timeline(run)
		self.assertEqual(t["status"], "Failed")
		self.assertIn("Subcontracting", t["error"]["suggestion"])
		self.assertIn("erpnext and thinknxg_rental", t["error"]["suggestion"])
		self.assertNotIn("Retry", t["actions"])
		self.assertNotIn("prepare_repo.yml", self.calls)  # nothing was started
		with self.assertRaises(frappe.ValidationError):
			runs.retry_failed_stage(run)

	def test_retry_runs_only_the_failed_stage(self):
		self.create_site = {
			"state": "exited",
			"exit_code": 1,
			"log": "Installing thinknxg_rental\nError: boom",
		}
		self.prepare()
		_, run = self.deploy()
		self.calls.clear()
		self.create_site = {"state": "exited", "exit_code": 0, "log": "ok"}
		out = api.deployment_action("retry", run=run)
		self.assertEqual(out["status"], 200)
		self.assertEqual(self.queued[-1], run)
		result = runs.execute_run(run, user="Administrator")
		self.assertEqual(result["status"], 200)
		for done in ("prepare_repo.yml", "render_pwd.yml", "compose_up.yml"):
			self.assertNotIn(done, self.calls)
		self.assertIn("install_missing_apps.yml", self.calls)
		st = self.stages(run)
		self.assertEqual(st["install"]["retry_count"], 1)
		self.assertEqual(runs.timeline(run)["status"], "Completed")
		self.assertEqual(self.site_status(), "Deployed")

	def test_resume_after_worker_restart(self):
		self.prepare()
		_, run = self.deploy()
		# simulate a worker that died during "start"
		doc = frappe.get_doc("Deployment Run", run)
		for row in doc.stages:
			if row.stage_key in ("start", "install", "health", "finish"):
				row.status = "Running" if row.stage_key == "start" else "Pending"
		doc.status, doc.heartbeat_at = "Running", add_to_date(now_datetime(), hours=-3)
		doc.save()
		self.assertEqual(runs.mark_stale_runs(self.name), [run])
		t = runs.timeline(run)
		self.assertEqual(t["status"], "Interrupted")
		self.assertEqual(self.stages(run)["start"]["status"], "Interrupted")
		self.assertIn("Resume", t["actions"])
		runs.resume(run)
		runs.execute_run(run, user="Administrator")
		self.assertEqual(runs.timeline(run)["status"], "Completed")

	def test_resume_checks_completed_stages_before_skipping_them(self):
		self.prepare()
		_, run = self.deploy()
		doc = frappe.get_doc("Deployment Run", run)  # the run completed, then the server lost its services
		doc.status = "Interrupted"
		for row in doc.stages:
			if row.stage_key in ("install", "health", "finish"):
				row.status = "Pending"
		doc.save()
		self.probe = dict(GOOD_PROBE, services_running=[])
		self.calls.clear()
		runs.resume(run)
		runs.execute_run(run, user="Administrator")
		self.assertIn("compose_up.yml", self.calls)  # "start" was Completed but is not true any more
		self.assertNotIn("prepare_repo.yml", self.calls)

	def test_a_second_run_cannot_start_while_one_is_active(self):
		self.prepare()
		out = frappe.get_doc("thinkNXG Site", self.name).deploy_site()
		run = frappe.get_doc("Deployment Run", out["run"])
		run.status, run.heartbeat_at = "Running", now_datetime()
		run.save()
		with patch.object(runs, "_is_job_alive", lambda n: True):
			with self.assertRaises(frappe.ValidationError):
				runs.redeploy(self.name, "Fresh")
			with self.assertRaises(frappe.ValidationError):
				runs.start_run(self.name, "Fresh")

	def test_fresh_redeploy_runs_everything_and_keeps_history(self):
		self.create_site = {"state": "exited", "exit_code": 1, "log": "Installing erpnext\nError: boom"}
		self.prepare()
		_, first = self.deploy()
		self.create_site = {"state": "exited", "exit_code": 0, "log": "ok"}
		self.calls.clear()
		out = runs.redeploy(self.name, "Fresh")
		self.assertNotEqual(out["run"], first)
		runs.execute_run(out["run"], user="Administrator")
		for pb in ("prepare_repo.yml", "render_pwd.yml", "compose_up.yml"):
			self.assertIn(pb, self.calls)
		hist = api.deployment_history(self.name)
		self.assertEqual([h["attempt"] for h in hist], [2, 1])
		self.assertEqual(hist[0]["status"], "Completed")
		self.assertEqual(hist[1]["status"], "Paused")

	def test_cancel_a_paused_run(self):
		self.create_site = {"state": "exited", "exit_code": 1, "log": "Installing erpnext\nError: boom"}
		self.prepare()
		_, run = self.deploy()
		out = api.deployment_action("cancel", run=run)
		self.assertEqual(out["status"], 200)
		t = runs.timeline(run)
		self.assertEqual(t["status"], "Cancelled")
		self.assertNotIn("Running", [s["status"] for s in t["stages"]])
		with self.assertRaises(frappe.ValidationError):
			runs.resume(run)

	def test_pause_request_stops_at_the_next_stage(self):
		self.prepare()
		out = frappe.get_doc("thinkNXG Site", self.name).deploy_site()
		run = out["run"]
		doc = frappe.get_doc("Deployment Run", run)
		doc.status = "Running"
		doc.save()
		frappe.cache().set_value(runs._ctl_key(run), "pause")
		result = runs.execute_run(run, user="Administrator")
		self.assertEqual(result["status"], 200)
		self.assertEqual(runs.timeline(run)["status"], "Paused")
		self.assertEqual(runs.timeline(run)["stages"][4]["status"], "Pending")

	def test_secrets_never_reach_the_stored_error(self):
		self.fail["compose_up.yml"] = f"login failed with password {SECRET} for user"
		self.prepare()
		_, run = self.deploy()
		doc = frappe.get_doc("Deployment Run", run)
		blob = json.dumps(doc.as_dict(), default=str)
		self.assertNotIn(SECRET, blob)
		self.assertNotIn(SECRET, json.dumps(runs.timeline(run), default=str))

	def test_the_old_stopped_site_start_is_unchanged(self):
		frappe.db.set_value("thinkNXG Site", self.name, "status", "Stopped")
		self.calls.clear()
		with patch.object(thinkNXGSite, "_run", lambda self, pb, *a, **k: calls.append(pb) or {}) as _:
			calls = self.calls
			out = frappe.get_doc("thinkNXG Site", self.name).deploy_site()
		self.assertEqual(out["status"], 200)
		self.assertEqual(self.calls, ["compose_up.yml"])
		self.assertFalse(frappe.db.exists("Deployment Run", {"site": self.name}))

	def test_a_site_deployed_before_tracking_can_be_redeployed_and_checked(self):
		frappe.db.set_value("thinkNXG Site", self.name, "status", "Deployed")
		self.assertEqual(api.deployment_history(self.name), [])
		# apps are missing on the server although the site says Deployed (the old flow never checked)
		self.probe = dict(GOOD_PROBE, installed_apps=["frappe", "erpnext"])
		out = api.deployment_action("redeploy", site=self.name, mode="Fresh")
		self.assertEqual(out["status"], 200)
		result = runs.execute_run(out["run"], user="Administrator")
		self.assertEqual(result["status"], 500)
		t = runs.timeline(out["run"])
		self.assertEqual(t["error"]["app"], "thinknxg_rental")
		self.assertIn("thinknxg_rental", t["stages"][5]["error"])
