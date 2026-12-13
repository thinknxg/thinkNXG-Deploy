# Copyright (c) 2026, thinkNXG Technologies and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class BackupAuditLog(Document):
	def on_trash(self):
		if frappe.session.user != "Administrator":
			frappe.throw(_("Audit log entries cannot be deleted."))
