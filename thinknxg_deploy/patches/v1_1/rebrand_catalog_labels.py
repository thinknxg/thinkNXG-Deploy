"""Move stored catalog labels to the thinkNXG wording.

Only values that still equal the old seeded wording are changed, so anything
an operator edited by hand is left alone.
"""

import frappe

VERSION_TITLES = {
	"version-16": ("Frappe Version 16", "thinkNXG Version 16"),
	"version-15": ("Frappe Version 15", "thinkNXG Version 15"),
}
VERSION_DESCRIPTIONS = (
	("Frappe Framework v16 stack", "thinkNXG Framework v16 stack"),
	("Frappe Framework v15 stack", "thinkNXG Framework v15 stack"),
)
BADGES = {
	"/assets/thinknxg_deploy/images/frappe-version-16.svg": "/assets/thinknxg_deploy/images/thinknxg-version-16.svg",
	"/assets/thinknxg_deploy/images/frappe-version-15.svg": "/assets/thinknxg_deploy/images/thinknxg-version-15.svg",
}


def _replace(doctype, field, old, new):
	if frappe.db.table_exists(doctype) and frappe.db.has_column(doctype, field):
		frappe.db.set_value(doctype, {field: old}, field, new, update_modified=False)


def execute():
	for name, (old, new) in VERSION_TITLES.items():
		if frappe.db.get_value("App Version", name, "version") == old:
			frappe.db.set_value("App Version", name, "version", new, update_modified=False)
	for old, new in BADGES.items():
		_replace("App Version", "badge_image", old, new)
	for name, description in frappe.get_all("App Version", fields=["name", "description"], as_list=True):
		for old, new in VERSION_DESCRIPTIONS:
			if description and description.startswith(old):
				frappe.db.set_value(
					"App Version", name, "description", new + description[len(old) :], update_modified=False
				)

	_replace("Apps", "app_category", "Frappe Official", "Upstream")
	_replace("App Catalog Source", "app_category", "Frappe Official", "Upstream")
	_replace("App Catalog Source Repo", "status", "Not a Frappe App", "Not an App")
