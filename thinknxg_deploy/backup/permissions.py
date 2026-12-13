"""Site-level access control for backup records: you see a site's backups only if you can see the site."""

import frappe


def _is_manager(user: str) -> bool:
	return user == "Administrator" or "System Manager" in frappe.get_roles(user)


def site_backup_conditions(user: str | None = None) -> str:
	user = user or frappe.session.user
	if _is_manager(user):
		return ""
	return "`tabSite Backup`.`site` in (select `name` from `tabthinkNXG Site` where `owner` = {})".format(
		frappe.db.escape(user)
	)


def restore_run_conditions(user: str | None = None) -> str:
	user = user or frappe.session.user
	if _is_manager(user):
		return ""
	return "`tabRestore Run`.`site` in (select `name` from `tabthinkNXG Site` where `owner` = {})".format(
		frappe.db.escape(user)
	)


def site_backup_has_permission(doc, ptype=None, user=None, **kwargs):
	"""Backup records are read-only for users; changes go through the backup APIs."""
	user = user or frappe.session.user
	if _is_manager(user):
		return True
	if ptype not in (None, "read", "report"):
		return False
	return bool(frappe.has_permission("thinkNXG Site", "read", doc=doc.site, user=user))
