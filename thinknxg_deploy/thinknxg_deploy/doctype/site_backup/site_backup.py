# Copyright (c) 2026, thinkNXG Technologies and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class SiteBackup(Document):
	def on_trash(self):
		if self.status in ("Queued", "Running") or self.in_use:
			frappe.throw(_("A backup that is running or being restored cannot be deleted."))
		if self.status == "Completed":
			frappe.throw(_("Use Delete Backup in the backups list so the stored files are removed too."))
