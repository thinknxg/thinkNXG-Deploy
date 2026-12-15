# Copyright (c) 2026, thinkNXG Technologies and Contributors
# See license.txt

import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from thinknxg_deploy import api
from thinknxg_deploy.thinknxg_deploy.doctype.thinknxg_site import thinknxg_site as site_module

GOOD = "Sup3r-Secret-Pass-9"


class TestAdminPassword(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		server = frappe.get_all("Server", pluck="name", limit=1)[0]
		self.name = "PWD-1"
		frappe.db.delete("thinkNXG Site", {"name": self.name})
		doc = frappe.get_doc(
			{
				"doctype": "thinkNXG Site",
				"bench_name": "pwdone",
				"site_url": "pwdone.example.test",
				"server_name": server,
				"status": "Deployed",
			}
		)
		doc.name = self.name
		doc.db_insert()
		frappe.db.set_value("thinkNXG Site", self.name, "docstatus", 1)
		from frappe.utils.password import set_encrypted_password

		set_encrypted_password("thinkNXG Site", self.name, "old-admin-pass", "admin_password")
		set_encrypted_password("thinkNXG Site", self.name, "db-pass-123456", "db_password")
		frappe.db.commit()
		self.calls = []
		self.result = {"status": "success"}

		def fake(**kw):
			self.calls.append(kw)
			return self.result

		p = patch.object(site_module, "run_playbook", fake)
		p.start()
		self.addCleanup(p.stop)
		self.addCleanup(self.cleanup)

	def cleanup(self):
		frappe.set_user("Administrator")
		frappe.db.delete("thinkNXG Site", {"name": self.name})
		frappe.db.delete("__Auth", {"doctype": "thinkNXG Site", "name": self.name})
		frappe.db.delete("Comment", {"reference_doctype": "thinkNXG Site", "reference_name": self.name})
		frappe.db.commit()

	def stored(self):
		return frappe.get_doc("thinkNXG Site", self.name).get_password("admin_password")

	def test_the_password_is_changed_on_the_site_and_kept_in_step_here(self):
		out = api.change_admin_password(self.name, GOOD, GOOD)
		self.assertEqual(out["status"], "success")
		call = self.calls[0]
		self.assertEqual(call["playbook_path"], "change_admin_password.yml")
		self.assertEqual(call["extra_vars"]["new_password"], GOOD)
		self.assertIn(GOOD, call["secrets"])  # so the runner redacts it from every log
		self.assertEqual(self.stored(), GOOD)
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{"reference_name": self.name, "content": ["like", "%Administrator password changed%"]},
			)
		)

	def test_the_password_is_never_returned_or_written_to_the_comment(self):
		out = api.change_admin_password(self.name, GOOD, GOOD)
		self.assertNotIn(GOOD, json.dumps(out))
		comments = frappe.get_all("Comment", filters={"reference_name": self.name}, pluck="content")
		self.assertFalse(any(GOOD in c for c in comments))

	def test_a_failure_leaves_the_stored_password_and_hides_the_new_one(self):
		self.result = {"status": "failed", "stderr": f"boom {GOOD}", "stdout": "", "rc": 2}
		out = api.change_admin_password(self.name, GOOD, GOOD)
		self.assertEqual(out["status"], "error")
		self.assertNotIn(GOOD, json.dumps(out))
		self.assertEqual(self.stored(), "old-admin-pass")

	def test_an_exception_message_is_redacted(self):
		def boom(**kw):
			raise Exception(f"ssh failed with {GOOD}")

		with patch.object(site_module, "run_playbook", boom):
			out = api.change_admin_password(self.name, GOOD, GOOD)
		self.assertEqual(out["status"], "error")
		self.assertNotIn(GOOD, json.dumps(out))
		self.assertEqual(self.stored(), "old-admin-pass")

	def test_weak_or_mismatched_passwords_are_refused_without_contacting_the_server(self):
		for password, confirm in (
			(GOOD, GOOD + "x"),
			("Short1Aa", "Short1Aa"),
			("alllowercase1234", "alllowercase1234"),
			("NoDigitsHereAtAll", "NoDigitsHereAtAll"),
			(" " + GOOD, " " + GOOD),
			(GOOD + "\n", GOOD + "\n"),
			("A1a" * 50, "A1a" * 50),
		):
			self.assertEqual(
				api.change_admin_password(self.name, password, confirm)["status"], "error", password
			)
		self.assertEqual(self.calls, [])
		self.assertEqual(self.stored(), "old-admin-pass")

	def test_only_system_managers_can_change_it(self):
		email = "pwduser@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": "Pw",
					"send_welcome_email": 0,
					"roles": [{"role": "thinkNXG Deploy User"}],
				}
			).insert(ignore_permissions=True)
		frappe.set_user(email)
		try:
			with self.assertRaises(frappe.PermissionError):
				api.change_admin_password(self.name, GOOD, GOOD)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(self.calls, [])

	def test_only_deployed_sites_can_be_changed(self):
		frappe.db.set_value("thinkNXG Site", self.name, "status", "Stopped")
		out = api.change_admin_password(self.name, GOOD, GOOD)
		self.assertEqual(out["status"], "error")
		self.assertEqual(self.calls, [])

	def test_the_playbook_never_puts_the_password_on_a_command_line(self):
		from pathlib import Path

		text = (
			Path(site_module.__file__).parents[2] / "utils/ansible/playbooks/change_admin_password.yml"
		).read_text()
		self.assertIn('stdin: "{{ new_password }}"', text)
		self.assertIn("no_log: true", text)
		argv = text[text.index("argv:", text.index("Change the Administrator password")) :]
		self.assertEqual(argv.count("new_password"), 1)  # only the stdin line mentions it
