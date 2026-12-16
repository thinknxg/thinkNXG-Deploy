# Copyright (c) 2026, thinkNXG Technologies and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from thinknxg_deploy import api
from thinknxg_deploy.stack import resources
from thinknxg_deploy.thinknxg_deploy.doctype.thinknxg_site import thinknxg_site as site_module


class TestResourceProfile(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.name = "RP-1"
		frappe.db.delete("thinkNXG Site", {"name": self.name})
		server = frappe.get_all("Server", pluck="name", limit=1)[0]
		doc = frappe.get_doc(
			{
				"doctype": "thinkNXG Site",
				"bench_name": "rpone",
				"site_url": "rp.kreatao.com",
				"server_name": server,
				"status": "Deployed",
			}
		)
		doc.name = self.name
		doc.db_insert()
		frappe.db.commit()
		self.runs = []
		self.result = {"status": "success"}

		def fake(**kw):
			self.runs.append(kw)
			return self.result

		p = patch.object(site_module, "run_playbook", fake)
		p.start()
		self.addCleanup(p.stop)
		self.addCleanup(self.cleanup)

	def cleanup(self):
		frappe.set_user("Administrator")
		frappe.db.delete("thinkNXG Site", {"name": self.name})
		frappe.db.delete("Comment", {"reference_doctype": "thinkNXG Site", "reference_name": self.name})
		frappe.db.commit()

	def profile(self):
		return frappe.db.get_value("thinkNXG Site", self.name, "resource_profile")

	def test_new_sites_use_the_standard_profile(self):
		self.assertEqual(frappe.new_doc("thinkNXG Site").resource_profile, "Standard")
		self.assertEqual(resources.profile_vars(None), resources.profile_vars("Standard"))

	def apply(self, profile):
		"""The API queues a background job; run that job now, as the worker would."""
		queued = []
		with patch.object(frappe, "enqueue_doc", lambda *a, **kw: queued.append((a, kw))):
			out = api.set_resource_profile(self.name, profile)
		if out.get("status") == "Running":
			self.assertEqual(queued[0][0][2], "run_resource_profile")
			frappe.get_doc("thinkNXG Site", self.name).run_resource_profile(profile, user="Administrator")
		return out, api.resource_profile_status(self.name)

	def test_applying_a_profile_sends_exactly_its_settings_then_records_it(self):
		out, status = self.apply("Minimal")
		self.assertEqual(out["status"], "Running")
		self.assertEqual(status["status"], "Done")
		call = self.runs[0]
		self.assertEqual(call["playbook_path"], "apply_resource_profile.yml")
		want = resources.profile_vars("Minimal")
		self.assertEqual(call["extra_vars"]["resource_lines"], want["resource_lines"])
		self.assertEqual(call["extra_vars"]["gunicorn_workers"], want["gunicorn_workers"])
		self.assertEqual(self.profile(), "Minimal")

	def test_a_failed_change_keeps_the_recorded_profile_and_reports_why(self):
		self.result = {"status": "failed", "data": {"stderr": "boom"}}
		_out, status = self.apply("Light")
		self.assertEqual(status["status"], "Failed")
		self.assertTrue(status["error"])
		self.assertIn(self.profile(), (None, "Standard"))

	def test_unknown_profile_and_stopped_site_are_refused_before_queueing(self):
		self.assertEqual(self.apply("Turbo")[0]["status"], "error")
		frappe.db.set_value("thinkNXG Site", self.name, "status", "Stopped")
		self.assertEqual(self.apply("Light")[0]["status"], "error")
		self.assertEqual(self.runs, [])

	def test_a_second_change_is_refused_while_one_is_running(self):
		frappe.cache.set_value(f"thinknxg_profile::{self.name}", {"status": "Running"}, expires_in_sec=60)
		self.addCleanup(frappe.cache.delete_value, f"thinknxg_profile::{self.name}")
		out = api.set_resource_profile(self.name, "Light")
		self.assertEqual(out["status"], "error")

	def test_upgrades_and_redeploys_keep_the_profile(self):
		frappe.db.set_value("thinkNXG Site", self.name, "resource_profile", "Light")
		doc = frappe.get_doc("thinkNXG Site", self.name)
		version = frappe._dict(
			version="v16",
			mariadb_image="",
			mariadb_args="",
			mariadb_healthcheck="",
			redis_image="",
			default_docker_image="img:1",
		)
		with patch.object(site_module.thinkNXGSite, "get_version_doc", lambda s: version):
			stack = doc.get_stack_vars(docker_image="img:2")
		self.assertEqual(stack["resource_lines"]["backend"], ["cpu_shares: 2048"])
		self.assertEqual(stack["gunicorn_threads"], 2)

	def test_only_system_managers_can_change_it(self):
		email = "rpuser@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "Rp", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
		frappe.set_user(email)
		try:
			with self.assertRaises(frappe.PermissionError):
				api.set_resource_profile(self.name, "Light")
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(self.runs, [])
