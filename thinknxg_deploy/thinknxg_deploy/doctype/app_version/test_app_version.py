# Copyright (c) 2026, thinkNXG Technologies and Contributors
# See license.txt

import frappe
from frappe.tests import IntegrationTestCase


class IntegrationTestAppVersion(IntegrationTestCase):
	def test_version_16_recipe(self):
		v16 = frappe.get_doc("App Version", "version-16")
		self.assertEqual(v16.major, 16)
		self.assertEqual(v16.python_version, "3.14")
		self.assertTrue(v16.mariadb_image.startswith("mariadb:11"))
		self.assertEqual(frappe.db.get_value("App Version", {"is_default": 1}, "name"), "version-16")

	def test_single_default(self):
		v15 = frappe.get_doc("App Version", "version-15")
		v15.is_default = 1
		v15.save()
		try:
			self.assertEqual(frappe.db.count("App Version", {"is_default": 1}), 1)
		finally:
			v16 = frappe.get_doc("App Version", "version-16")
			v16.is_default = 1
			v16.save()

	def test_rejects_unsafe_mariadb_args(self):
		v16 = frappe.get_doc("App Version", "version-16")
		v16.mariadb_args = "--ok\n; rm -rf /"
		with self.assertRaises(frappe.ValidationError):
			v16.save()
