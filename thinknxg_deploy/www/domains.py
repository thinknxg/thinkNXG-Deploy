from thinknxg_deploy.thinknxg_deploy.utils import overview
from thinknxg_deploy.thinknxg_deploy.utils.web import require_login, ui_context


def get_context(context):
	require_login("/domains")
	context.no_cache = 1
	ui_context(context, "domains", "Domains")
	ips = {s.name: s.server_ip for s in overview.servers()}
	rows = []
	for s in overview.sites():
		if not s.site_url:
			continue
		rows.append(
			{
				"domain": s.site_url,
				"site": s.name,
				"server": s.server_label,
				"ip": ips.get(s.server_name, ""),
				"ssl": bool(s.ssl_enabled),
				"cert": s.get("ssl_status") or "",
				"expires": str(s.get("ssl_expires_on") or ""),
				"status": s.status,
				"badge": s.badge,
			}
		)
	context.domains = rows
	return context
