import frappe


def require_login(path: str) -> None:
	"""Send guests to the login page and back to ``path`` afterwards."""
	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = f"/login?redirect-to={path}"
		raise frappe.Redirect
