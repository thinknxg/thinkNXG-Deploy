# Copyright (c) 2026, thinkNXG Technologies and Contributors
# See license.txt

import frappe
from frappe.tests import IntegrationTestCase

from thinknxg_deploy.thinknxg_deploy.doctype.server.server import rename_server
from thinknxg_deploy.thinknxg_deploy.utils import overview


class TestServerName(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.created = []
		self.addCleanup(self.cleanup)

	def cleanup(self):
		frappe.set_user("Administrator")
		for name in self.created:
			frappe.db.delete("Server", {"name": name})
		frappe.db.commit()

	def make(self, ip, server_name=None):
		doc = frappe.get_doc(
			{
				"doctype": "Server",
				"server_ip": ip,
				"ssh_user": "root",
				"ssh_port": 22,
				"server_name": server_name,
			}
		).insert(ignore_permissions=True)
		self.created.append(doc.name)
		return doc

	def test_a_custom_name_is_kept_and_the_id_does_not_change(self):
		doc = self.make("10.9.9.1", "Muscat Production")
		self.assertEqual(doc.server_name, "Muscat Production")
		self.assertTrue(doc.name.startswith("SERVER-"))
		doc.save()
		self.assertEqual(frappe.db.get_value("Server", doc.name, "server_name"), "Muscat Production")

	def test_without_a_name_the_ip_is_shown(self):
		doc = self.make("10.9.9.2")
		self.assertEqual(doc.server_name, "10.9.9.2")

	def test_rename_changes_what_the_pages_show(self):
		doc = self.make("10.9.9.3", "Old name")
		out = rename_server(doc.name, "  Hetzner   Falkenstein ")
		self.assertEqual(out["server_name"], "Hetzner Falkenstein")
		self.assertEqual(overview.server_labels([doc.name]), {doc.name: "Hetzner Falkenstein"})
		self.assertEqual(frappe.get_doc("Server", doc.name).name, doc.name)

	def test_names_must_be_unique_and_not_empty(self):
		first = self.make("10.9.9.4", "Shared name")
		second = self.make("10.9.9.5", "Other name")
		with self.assertRaises(frappe.ValidationError):
			rename_server(second.name, "Shared name")
		with self.assertRaises(frappe.ValidationError):
			rename_server(second.name, "   ")
		with self.assertRaises(frappe.ValidationError):
			rename_server(second.name, "x" * 141)
		self.assertEqual(frappe.db.get_value("Server", first.name, "server_name"), "Shared name")
		self.assertEqual(frappe.db.get_value("Server", second.name, "server_name"), "Other name")

	def test_saving_a_server_with_the_same_name_does_not_clash_with_itself(self):
		doc = self.make("10.9.9.6", "Solo")
		doc.ssh_user = "admin"
		doc.save()
		self.assertEqual(doc.server_name, "Solo")

	def test_users_cannot_rename_servers_they_cannot_write(self):
		doc = self.make("10.9.9.7", "Locked")
		email = "srvname@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "Sn", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
		frappe.set_user(email)
		try:
			with self.assertRaises(frappe.PermissionError):
				rename_server(doc.name, "Hacked")
		finally:
			frappe.set_user("Administrator")

	def test_connection_details_are_found_by_id_whatever_the_server_is_called(self):
		from thinknxg_deploy.thinknxg_deploy.utils.ansible.src.AnsibleRunner import AnsibleOps

		doc = self.make("10.9.9.8", "Custom label")
		host, user, port, _ = AnsibleOps(ansible_playbook_bin="x", ansible_bin="x")._get_server_conn(
			server_name=doc.name
		)
		self.assertEqual((host, user, port), ("10.9.9.8", "root", 22))
