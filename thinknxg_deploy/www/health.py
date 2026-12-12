from thinknxg_deploy.thinknxg_deploy.utils import overview
from thinknxg_deploy.thinknxg_deploy.utils.web import require_login, ui_context


def get_context(context):
	require_login("/health")
	context.no_cache = 1
	ui_context(context, "health", "System Health")
	context.servers = overview.servers()
	context.sites = overview.sites()
	return context
