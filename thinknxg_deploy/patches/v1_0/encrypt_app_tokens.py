"""Move access tokens that were stored as plain Data into the encrypted password store."""

import frappe
from frappe.utils.password import set_encrypted_password


def execute():
	if not frappe.db.has_column("Apps", "pat_token"):
		return
	for row in frappe.db.sql(
		"select name, pat_token from `tabApps` where ifnull(pat_token, '') != ''", as_dict=True
	):
		token = row.pat_token or ""
		if set(token) == {"*"}:
			continue  # already stored encrypted
		set_encrypted_password("Apps", row.name, token, "pat_token")
		frappe.db.set_value("Apps", row.name, "pat_token", "*" * len(token), update_modified=False)
