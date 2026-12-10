import frappe
from frappe.utils.user import is_website_user

__version__ = "1.0.0"


def has_app_permission():
	if frappe.session.user == "Administrator":
		return True

	if is_website_user():
		return False

	return True


def add_user_role(doc, event=None):
	doc.add_roles("thinkNXG Deploy User")


@frappe.whitelist()
def get_admin_password(site_name):
	if not frappe.has_permission("thinkNXG Site", "read", site_name):
		frappe.throw(
			frappe._("You do not have permission to access this thinkNXG Site"), frappe.PermissionError
		)

	site = frappe.get_cached_doc("thinkNXG Site", site_name)
	return site.get_password("admin_password")
