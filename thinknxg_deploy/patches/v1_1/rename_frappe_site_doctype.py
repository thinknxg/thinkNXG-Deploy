"""Rename the "Frappe Site" doctype to "thinkNXG Site", keeping every record.

Runs before model sync, so the new doctype definition is synced onto the
renamed table. rename_doc renames the table and updates Link and Table
options, parenttypes and permissions that point at the old name.
"""

import frappe
from frappe.model.rename_doc import rename_doc

OLD = "Frappe Site"
NEW = "thinkNXG Site"


def execute():
	if not frappe.db.exists("DocType", OLD) or frappe.db.exists("DocType", NEW):
		return
	rename_doc("DocType", OLD, NEW, force=True, ignore_permissions=True)

	# Records that name the doctype by value rather than by Link field.
	for doctype, field in (
		("Custom DocPerm", "parent"),
		("Onboarding Step", "reference_document"),
		("Workspace Link", "link_to"),
		("Workspace Shortcut", "link_to"),
		("DocType Link", "link_doctype"),
	):
		if frappe.db.table_exists(doctype) and frappe.db.has_column(doctype, field):
			frappe.db.set_value(doctype, {field: OLD}, field, NEW, update_modified=False)
