# Copyright (c) 2026, thinkNXG Technologies and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class ImportedSite(Document):
	@frappe.whitelist()
	def rescan(self) -> dict:
		"""Scan the server again; all its imported sites are refreshed (in the background)."""
		from thinknxg_deploy.thinknxg_deploy.doctype.server.server import start_site_scan

		self.check_permission("write")
		return start_site_scan(self.server)
