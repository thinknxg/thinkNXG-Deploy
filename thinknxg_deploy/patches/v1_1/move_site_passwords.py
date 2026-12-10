"""Move data the doctype rename left under the old "Frappe Site" name.

rename_doc renames the table and the Link / Table fields that point at a
doctype, but not rows that store the doctype name as plain data. The most
important are the encrypted passwords in __Auth (database and administrator
passwords of every site): without them, upgrades, backups and restores stop
with "Password not found for thinkNXG Site ...".

Safe to run more than once. A password already saved under the new name is
kept and the old copy is left alone.
"""

import frappe

OLD = "Frappe Site"
NEW = "thinkNXG Site"

# (doctype, field holding a doctype name)
REFERENCES = (
	("File", "attached_to_doctype"),
	("Version", "ref_doctype"),
	("Comment", "reference_doctype"),
	("Communication", "reference_doctype"),
	("Activity Log", "reference_doctype"),
	("ToDo", "reference_type"),
	("Error Log", "reference_doctype"),
	("Notification Log", "document_type"),
	("Dynamic Link", "link_doctype"),
	("DocShare", "share_doctype"),
)


def execute():
	move_passwords()
	for doctype, field in REFERENCES:
		if frappe.db.table_exists(doctype) and frappe.db.has_column(doctype, field):
			frappe.db.set_value(doctype, {field: OLD}, field, NEW, update_modified=False)


def move_passwords():
	auth = frappe.qb.Table("__Auth")
	old_rows = (
		frappe.qb.from_(auth).select(auth.name, auth.fieldname).where(auth.doctype == OLD).run(as_dict=True)
	)
	for row in old_rows:
		exists = (
			frappe.qb.from_(auth)
			.select(auth.name)
			.where((auth.doctype == NEW) & (auth.name == row.name) & (auth.fieldname == row.fieldname))
			.run()
		)
		if exists:
			continue
		(
			frappe.qb.update(auth)
			.set(auth.doctype, NEW)
			.where((auth.doctype == OLD) & (auth.name == row.name) & (auth.fieldname == row.fieldname))
		).run()
