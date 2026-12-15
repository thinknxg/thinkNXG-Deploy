import frappe


def execute():
	"""Sites that finished deploying while still drafts were left out of the dashboard, backups and upgrades."""
	for name in frappe.get_all("thinkNXG Site", filters={"docstatus": 0, "status": "Deployed"}, pluck="name"):
		doc = frappe.get_doc("thinkNXG Site", name)
		try:
			doc.flags.ignore_permissions = True
			doc.submit()
		except Exception:
			frappe.log_error(frappe.get_traceback(), f"Could not submit deployed site {name}")
