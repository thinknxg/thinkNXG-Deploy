import frappe

from thinknxg_deploy.thinknxg_deploy.utils.web import require_login, ui_context


def get_context(context):
	"""My Sites: deployed sites, installed apps, update checks, backups and upgrades."""
	require_login("/sites")
	context.no_cache = 1
	ui_context(context, "sites", "Applications")
	return context
