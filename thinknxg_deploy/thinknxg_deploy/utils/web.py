import frappe


def require_login(path: str) -> None:
	"""Send guests to the login page and back to ``path`` afterwards."""
	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = f"/login?redirect-to={path}"
		raise frappe.Redirect


NAV = (
	("Overview", (("dashboard", "Dashboard", "layout-dashboard", "/dashboard"),)),
	(
		"Infrastructure",
		(
			("servers", "Servers", "server", "/servers"),
			("sites", "Applications", "boxes", "/sites"),
			("domains", "Domains", "globe", "/domains"),
			("deployments", "Deployments", "rocket", "/deployments"),
		),
	),
	(
		"Monitoring",
		(
			("logs", "Activity Logs", "activity", "/log"),
			("health", "System Health", "heart-pulse", "/health"),
			("history", "Deployment History", "history", "/deployments?view=history"),
		),
	),
	(
		"Management",
		(
			("ssh-keys", "SSH Keys", "key-round", "/ssh-keys"),
			("settings", "Settings", "settings", "/settings"),
			("team", "Team & Users", "users", "/app/user"),
		),
	),
)

DOCS_URL = "https://docs.thinknxg.com/thinknxgframework"


def ui_context(context, nav: str, title: str, crumbs=None) -> None:
	"""Fill the template context used by the app shell (sidebar, top bar, search, alerts)."""
	user = frappe.session.user
	context.nav = nav
	context.nav_groups = NAV
	context.page_title = title
	context.crumbs = crumbs or []
	context.docs_url = DOCS_URL
	context.full_name = frappe.utils.get_fullname(user) or user
	context.user_email = user
	context.user_image = frappe.db.get_value("User", user, "user_image") or ""
	context.is_admin = "System Manager" in frappe.get_roles(user)
	context.search_index = _search_index()
	context.notifications = _notifications()


def _search_index() -> list[dict]:
	items = [
		{"label": label, "hint": group, "url": url, "icon": icon}
		for group, links in NAV
		for _key, label, icon, url in links
	]
	items.append({"label": "Add New Server", "hint": "Action", "url": "/self-host", "icon": "plus"})
	try:
		for row in frappe.get_list("Server", fields=["name", "server_ip"], limit_page_length=50):
			items.append(
				{
					"label": row.server_ip or row.name,
					"hint": "Server",
					"url": f"/server?name={row.name}",
					"icon": "server",
				}
			)
		for row in frappe.get_list(
			"thinkNXG Site",
			filters={"docstatus": ["<", 2]},
			fields=["name", "site_url"],
			limit_page_length=50,
		):
			items.append(
				{"label": row.site_url or row.name, "hint": "Application", "url": "/sites", "icon": "boxes"}
			)
	except frappe.PermissionError:
		pass
	return items


def _notifications() -> list[dict]:
	"""Failures from the last 3 days that the user can see."""
	since = frappe.utils.add_days(frappe.utils.now_datetime(), -3)
	out = []
	try:
		for row in frappe.get_list(
			"Ansible Log",
			filters={"status": ["in", ["Failed", "Unreachable"]], "executed_on": [">", since]},
			fields=["name", "operation", "server_name", "status", "executed_on"],
			order_by="executed_on desc",
			limit_page_length=5,
		):
			out.append(
				{
					"title": f"{row.operation} {row.status.lower()}",
					"detail": row.server_name or "",
					"time": row.executed_on,
					"url": "/log",
				}
			)
		for row in frappe.get_list(
			"Site Upgrade",
			filters={"status": "Failed", "modified": [">", since]},
			fields=["name", "site", "modified"],
			order_by="modified desc",
			limit_page_length=5,
		):
			out.append({"title": "Upgrade failed", "detail": row.site, "time": row.modified, "url": "/sites"})
	except frappe.PermissionError:
		pass
	out.sort(key=lambda n: str(n["time"]), reverse=True)
	return out[:6]
