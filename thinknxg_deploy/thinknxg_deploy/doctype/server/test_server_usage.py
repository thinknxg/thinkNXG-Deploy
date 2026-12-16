# Copyright (c) 2026, thinkNXG Technologies and Contributors
# See license.txt

import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from thinknxg_deploy.thinknxg_deploy.doctype.server import server as server_module


def marker(name, payload):
	return {
		"status": "success",
		"data": {
			"raw_json": {"plays": [{"tasks": [{"hosts": {"h": {"msg": f"{name} {json.dumps(payload)}"}}}]}]}
		},
	}


USAGE = {
	"containers": [
		{
			"name": "rpone-backend-1",
			"project": "rpone",
			"service": "backend",
			"state": "running",
			"restarts": 0,
			"cpu": "250%",
			"mem": "800MiB / 7GiB",
			"log_bytes": 1000,
		},
		{
			"name": "other-db-1",
			"project": "other",
			"service": "db",
			"state": "running",
			"restarts": 0,
			"cpu": "10%",
			"mem": "300MiB / 7GiB",
			"log_bytes": 0,
		},
	],
	"host_top": [{"pid": "1", "comm": "mariadbd", "cpu": "12", "mem": "3"}],
	"docker_df": [{"type": "Images", "count": "4", "size": "9GB", "reclaimable": "4GB (40%)"}],
	"journal": "",
}


class TestServerUsage(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.server = frappe.get_all("Server", pluck="name", limit=1)[0]
		frappe.db.delete("thinkNXG Site", {"name": "SU-1"})
		doc = frappe.get_doc(
			{
				"doctype": "thinkNXG Site",
				"bench_name": "RPONE",
				"site_url": "su.kreatao.com",
				"server_name": self.server,
				"status": "Deployed",
			}
		)
		doc.name = "SU-1"
		doc.db_insert()
		frappe.db.commit()
		self.addCleanup(
			lambda: (
				frappe.set_user("Administrator"),
				frappe.db.delete("thinkNXG Site", {"name": "SU-1"}),
				frappe.db.commit(),
			)
		)

	def test_usage_is_grouped_by_site_and_explained(self):
		with patch.object(server_module, "run_playbook", lambda **kw: marker("THINKNXG_USAGE", USAGE)):
			server_module.run_usage(self.server)
		out = server_module.get_usage(self.server)
		self.assertEqual(out["status"], "Done")
		top = out["sites"][0]
		self.assertEqual((top["project"], top["site"], top["site_url"]), ("rpone", "SU-1", "su.kreatao.com"))
		self.assertEqual(top["cpu_cores"], 2.5)
		self.assertTrue(out["recommendations"])
		self.assertEqual(out["docker_df"][0]["type"], "Images")

	def test_a_failed_measurement_is_reported_not_raised(self):
		with patch.object(
			server_module,
			"run_playbook",
			lambda **kw: {"status": "failed", "data": {"stderr": "docker: not found"}},
		):
			server_module.run_usage(self.server)
		out = server_module.get_usage(self.server)
		self.assertEqual(out["status"], "Failed")
		self.assertTrue(out["error"])

	def test_cleanup_only_passes_known_options_to_the_playbook(self):
		calls = []

		def fake(**kw):
			calls.append(kw)
			return marker(
				"THINKNXG_CLEANUP",
				{
					"used_before": 5 * 1024**3,
					"used_after": 3 * 1024**3,
					"free_after": 9 * 1024**3,
					"logs_emptied": 2,
				},
			)

		with patch.object(server_module, "run_playbook", fake):
			server_module.run_cleanup(self.server, {"images": True, "logs": True}, user="Administrator")
		self.assertEqual(calls[0]["playbook_path"], "server_cleanup.yml")
		self.assertEqual(set(calls[0]["extra_vars"]), set(server_module.CLEANUP_OPTIONS))
		self.assertTrue(calls[0]["extra_vars"]["images"] and not calls[0]["extra_vars"]["apt"])
		out = server_module.get_cleanup(self.server)
		self.assertEqual(out["status"], "Done")
		self.assertEqual(out["result"]["freed_bytes"], 2 * 1024**3)

	def test_cleanup_needs_a_choice_and_a_system_manager(self):
		with self.assertRaises(frappe.ValidationError):
			server_module.start_cleanup(
				self.server, ["rm -rf /"]
			)  # unknown options are dropped, leaving nothing
		email = "cleanuser@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "Cl", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
		frappe.set_user(email)
		try:
			with self.assertRaises(frappe.PermissionError):
				server_module.start_cleanup(self.server, ["images"])
		finally:
			frappe.set_user("Administrator")
