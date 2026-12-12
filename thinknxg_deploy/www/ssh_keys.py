import frappe

from thinknxg_deploy.thinknxg_deploy.doctype.server.server import Server
from thinknxg_deploy.thinknxg_deploy.utils import overview
from thinknxg_deploy.thinknxg_deploy.utils.web import require_login, ui_context


def get_context(context):
	require_login("/ssh-keys")
	context.no_cache = 1
	ui_context(context, "ssh-keys", "SSH Keys")
	context.public_key = Server._read_local_public_key()
	context.servers = overview.servers()
	context.user = frappe.session.user
	return context
