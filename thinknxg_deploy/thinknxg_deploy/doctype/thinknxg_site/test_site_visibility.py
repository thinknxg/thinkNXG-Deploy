# Copyright (c) 2026, thinkNXG Technologies and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from thinknxg_deploy import api
from thinknxg_deploy.thinknxg_deploy.utils import overview


class TestSiteVisibility(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.created = []
		self.addCleanup(self.cleanup)

	def cleanup(self):
		for name in self.created:
			frappe.db.delete("thinkNXG Site", {"name": name})
		frappe.db.commit()

	def make(self, tag, status, docstatus):
		server = frappe.get_all("Server", pluck="name", limit=1)[0]
		doc = frappe.get_doc(
			{
				"doctype": "thinkNXG Site",
				"bench_name": f"vis{tag}",
				"site_url": f"vis{tag}.example.test",
				"server_name": server,
				"status": status,
			}
		)
		doc.name = f"VIS-{tag}"
		frappe.db.delete("thinkNXG Site", {"name": doc.name})
		doc.db_insert()
		frappe.db.set_value("thinkNXG Site", doc.name, "docstatus", docstatus)
		self.created.append(doc.name)
		return doc.name

	def test_deployed_drafts_and_failed_sites_are_listed_with_their_real_status(self):
		deployed_draft = self.make("a", "Deployed", 0)
		failed = self.make("b", "Failed", 0)
		submitted = self.make("c", "Deployed", 1)
		cancelled = self.make("d", "Deployed", 2)
		rows = {r.name: r for r in overview.sites()}
		self.assertIn(deployed_draft, rows)
		self.assertIn(submitted, rows)
		self.assertEqual(rows[failed].status, "Failed")
		self.assertEqual(rows[failed].badge, "bad")
		self.assertNotIn(cancelled, rows)
		api_rows = {r["name"]: r for r in api.get_my_sites()}
		self.assertIn(deployed_draft, api_rows)
		self.assertEqual(api_rows[failed]["status"], "Failed")

	def test_dashboard_counts_only_deployed_sites_as_live(self):
		self.make("e", "Failed", 0)
		self.make("f", "Deployed", 1)
		rows = overview.sites()
		numbers = overview.dashboard_numbers([], rows, [])
		self.assertEqual(numbers["apps"], len([r for r in rows if r.status == "Deployed"]))
		self.assertGreater(numbers["apps_total"], numbers["apps"])

	def test_a_successful_deployment_submits_a_draft(self):
		name = self.make("g", "Ready To Deploy", 0)
		doc = frappe.get_doc("thinkNXG Site", name)
		with (
			patch.object(type(doc), "_run", lambda *a, **k: {}),
			patch.object(type(doc), "validate_server", lambda self: None),
			patch.object(frappe, "enqueue_doc"),
		):
			doc.flags.ignore_validate = True
			out = doc.deploy_site()
		self.assertEqual(out["status"], 200)
		self.assertEqual(frappe.db.get_value("thinkNXG Site", name, ["docstatus", "status"]), (1, "Deployed"))

	def test_a_failed_deployment_stays_failed_and_is_never_shown_as_deployed(self):
		name = self.make("h", "Ready To Deploy", 0)
		doc = frappe.get_doc("thinkNXG Site", name)

		def boom(*a, **k):
			raise Exception("compose failed")

		with (
			patch.object(type(doc), "_run", boom),
			patch.object(type(doc), "validate_server", lambda self: None),
		):
			doc.flags.ignore_validate = True
			out = doc.deploy_site()
		self.assertEqual(out["status"], 500)
		self.assertEqual(frappe.db.get_value("thinkNXG Site", name, ["docstatus", "status"]), (0, "Failed"))
		self.assertEqual({r.name: r.status for r in overview.sites()}[name], "Failed")

	def test_patch_submits_sites_that_were_left_as_deployed_drafts(self):
		from thinknxg_deploy.patches.v1_2.submit_deployed_sites import execute

		name = self.make("i", "Deployed", 0)
		other = self.make("j", "Failed", 0)
		with patch.object(frappe.model.document.Document, "_validate", lambda self: None):
			execute()
		self.assertEqual(frappe.db.get_value("thinkNXG Site", name, "docstatus"), 1)
		self.assertEqual(frappe.db.get_value("thinkNXG Site", other, "docstatus"), 0)
