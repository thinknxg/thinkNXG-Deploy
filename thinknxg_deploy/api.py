"""Public (logged-in) API used by the thinkNXG installer UI.

Every endpoint requires a logged-in user and checks document permissions.
Credentials (access tokens, SSH deploy keys) are accepted on input only; they
are stored encrypted and never returned or logged. Only the public half of a
deploy key is ever sent back to the browser.
"""

import ipaddress
import re
import socket
import subprocess

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit

from thinknxg_deploy.stack import catalog
from thinknxg_deploy.stack.compat import sort_tags
from thinknxg_deploy.stack.gitrepo import (
	REF_BRANCH,
	REF_TAG,
	GitClient,
	GitOperationError,
	RepoValidationError,
	parse_repo_url,
	scrub_app_name,
	validate_app_name,
	validate_ref,
)
from thinknxg_deploy.stack.redact import redact
from thinknxg_deploy.stack.sshkeys import SSHKeyError, host_key_fingerprints, scan_host_keys
from thinknxg_deploy.thinknxg_deploy.utils import sources
from thinknxg_deploy.utils.ansible_runner import AnsibleOps

_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$")


def _require_login():
	if frappe.session.user == "Guest":
		frappe.throw(_("Please log in to continue."), frappe.PermissionError)


# ---------------------------------------------------------------------------
# Server / domain checks
# ---------------------------------------------------------------------------


@frappe.whitelist()
def ping_server(**kwargs):
	"""Test SSH connectivity to a server that is being added."""
	_require_login()
	if not frappe.has_permission("Server", "create"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	try:
		host = (kwargs.get("host") or "").strip()
		user = (kwargs.get("user") or "").strip()
		port = kwargs.get("port")

		if not host or not user or not port:
			frappe.throw(_("Missing required connection details: provide 'host', 'user', and 'port'"))
		if not re.fullmatch(r"[A-Za-z0-9._-]{1,253}", host) or not re.fullmatch(
			r"[a-z_][a-z0-9_-]{0,31}", user
		):
			frappe.throw(_("Invalid host or user name."))
		port = int(port)
		if not 0 < port < 65536:
			frappe.throw(_("Invalid port."))

		result = AnsibleOps().run_ping(host=host, user=user, port=port)
		raw_json = result.get("raw_json", {})
		message = (
			raw_json.get("plays", [{}])[0].get("tasks", [{}])[0].get("hosts", {}).get(host, {}).get("msg", "")
		)
		ok = bool(result.get("ok"))
		return {"status": "success" if ok else "error", "ok": ok, "message": redact(str(message))}
	except Exception as e:
		return {"status": "error", "message": redact(str(e))}


@frappe.whitelist()
def check_domain_resolves_to_ip(domain: str, expected_ip: str) -> dict:
	"""Check whether a domain resolves to the server's IP address."""
	_require_login()
	domain = (domain or "").strip().lower().rstrip(".")
	if not _DOMAIN_RE.match(domain):
		return {"success": False, "resolved_ips": [], "message": _("Invalid domain name")}
	try:
		ipaddress.ip_address((expected_ip or "").strip())
	except ValueError:
		return {"success": False, "resolved_ips": [], "message": _("Invalid IP address")}
	expected_ip = expected_ip.strip()

	try:
		# Resolved with the system resolver (no external tool, no shell).
		try:
			infos = socket.getaddrinfo(domain, None, proto=socket.IPPROTO_TCP)
		except socket.gaierror:
			infos = []
		resolved_ips = sorted({info[4][0] for info in infos})
		if not resolved_ips:
			return {
				"success": False,
				"resolved_ips": [],
				"message": _("No A/AAAA records found for {0}").format(domain),
			}
		if expected_ip in resolved_ips:
			return {
				"success": True,
				"resolved_ips": resolved_ips,
				"message": _("{0} resolves to {1}").format(domain, expected_ip),
			}
		return {
			"success": False,
			"resolved_ips": resolved_ips,
			"message": _("{0} resolves to {1}, not {2}").format(domain, ", ".join(resolved_ips), expected_ip),
		}
	except Exception as e:
		frappe.log_error(f"Error while checking domain {domain}: {e}")
		return {"success": False, "resolved_ips": [], "message": _("DNS lookup failed")}


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


def _app_summary(doc) -> dict:
	return {
		"name": doc.name,
		"app_name": doc.app_name,
		"package": doc.scrubbed_name,
		"category": doc.app_category,
		"publisher": doc.publisher,
		"logo": doc.app_logo,
		"repo_url": doc.repo_url,
		"git_host": doc.git_host,
		"owner": doc.repository_owner,
		"branch": doc.branch,
		"ref_type": doc.ref_type,
		"is_public": doc.is_public,
		"is_framework": doc.is_framework,
		"order": doc.order,
		"validation_status": doc.validation_status,
		"detected_version": doc.detected_version,
		"required_apps": [a for a in (doc.required_apps or "").split("\n") if a],
		"version_refs": [
			{"frappe_version": r.frappe_version, "ref_type": r.ref_type, "ref": r.ref}
			for r in doc.version_refs
		],
		"mine": doc.owner == frappe.session.user,
	}


@frappe.whitelist()
def get_catalog(frappe_version: str | None = None) -> dict:
	"""Versions, framework sources and apps available to the current user."""
	_require_login()
	versions = frappe.get_all(
		"App Version",
		filters={"enabled": 1},
		fields=[
			"name",
			"version",
			"major",
			"is_default",
			"badge_image",
			"description",
			"python_version",
			"node_version",
		],
		order_by="major desc",
	)
	frappe_version = frappe_version or sources.get_default_version_name()
	names = sources.sort_by_catalog_order(
		frappe.get_list("Apps", filters={"enabled": 1}, pluck="name", order_by="app_name asc")
	)
	frameworks, apps = [], []
	for name in names:
		doc = frappe.get_cached_doc("Apps", name)
		if (
			not doc.is_public
			and doc.owner != frappe.session.user
			and "System Manager" not in frappe.get_roles()
		):
			continue
		refs = [r for r in doc.version_refs if r.frappe_version == frappe_version]
		if doc.version_refs and not refs:
			continue  # source does not offer this Frappe version
		summary = _app_summary(doc)
		summary["ref_type"], summary["ref"] = sources.ref_for_version(doc, frappe_version)
		(frameworks if doc.is_framework else apps).append(summary)
	return {
		"versions": versions,
		"frappe_version": frappe_version,
		"default_framework": sources.get_default_framework_app(),
		"categories": list(catalog.APP_CATEGORIES),
		"frameworks": frameworks,
		"apps": apps,
	}


# ---------------------------------------------------------------------------
# Custom app sources
# ---------------------------------------------------------------------------


_PENDING_KEY_TTL = 60 * 60


def _pending_key_cache(key_id: str) -> str:
	if not re.fullmatch(r"[a-f0-9]{20}", key_id or ""):
		frappe.throw(_("Invalid deploy key reference. Generate a new key."))
	return f"thinknxg_deploy:pending_ssh_key:{frappe.session.user}:{key_id}"


@frappe.whitelist(methods=["POST"])
def prepare_ssh_source(repo_url: str) -> dict:
	"""Step 1 of adding an SSH source: create a deploy key and look up the host keys.

	The private key is kept encrypted in the cache for an hour, bound to the
	current user; only the public key and fingerprints are returned.
	"""
	_require_login()
	if not frappe.has_permission("Apps", "create"):
		frappe.throw(_("Not permitted to add app sources."), frappe.PermissionError)
	try:
		repo = parse_repo_url(repo_url, allow_private_hosts=sources.allow_private_hosts())
		if not repo.is_ssh:
			frappe.throw(_("Use an SSH URL such as git@host:owner/repo.git for deploy keys."))
		values = sources.new_deploy_key_values("thinknxg-deploy")
		key_id = frappe.generate_hash(length=20)
		frappe.cache.set_value(
			_pending_key_cache(key_id), values["ssh_private_key_encrypted"], expires_in_sec=_PENDING_KEY_TTL
		)
		result = {
			"ok": True,
			"key_id": key_id,
			"public_key": values["ssh_public_key"],
			"fingerprint": values["ssh_key_fingerprint"],
			"known_hosts": "",
			"host_fingerprints": [],
		}
		try:
			known_hosts = scan_host_keys(repo.host, repo.port)
			result.update(
				{"known_hosts": known_hosts, "host_fingerprints": host_key_fingerprints(known_hosts)}
			)
		except SSHKeyError as exc:
			result["host_key_message"] = _(str(exc))
		return result
	except (RepoValidationError, GitOperationError) as exc:
		return {"ok": False, "message": redact(str(exc))}


def _ssh_values(repo, *, key_id=None, private_key=None, known_hosts=None) -> dict:
	"""Apps field values for an SSH source from a pending key or a pasted key."""
	if not known_hosts:
		frappe.throw(_("Pin the repository host keys before using an SSH source."))
	if private_key:
		try:
			values = sources.deploy_key_values(private_key, "thinknxg-deploy")
		except SSHKeyError as exc:
			frappe.throw(_(str(exc)), title=_("Invalid Deploy Key"))
	elif key_id:
		from frappe.utils.password import decrypt

		encrypted = frappe.cache.get_value(_pending_key_cache(key_id))
		if not encrypted:
			frappe.throw(_("The generated deploy key has expired. Generate a new key."))
		values = sources.deploy_key_values(decrypt(encrypted, key="Apps.ssh_private_key"), "thinknxg-deploy")
	else:
		frappe.throw(_("A deploy key is required for SSH repositories."))
	try:
		values.update(sources.known_hosts_values(known_hosts, repo))
	except SSHKeyError as exc:
		frappe.throw(_(str(exc)), title=_("Invalid Host Keys"))
	return values


def _ssh_credentials(values: dict) -> sources.Credentials:
	from frappe.utils.password import decrypt

	return sources.Credentials(
		ssh_private_key=decrypt(values["ssh_private_key_encrypted"], key="Apps.ssh_private_key"),
		known_hosts=values["ssh_known_hosts"],
	)


def register_app_source(
	*,
	app_name: str,
	repo_url: str,
	ref: str | None = None,
	ref_type: str | None = None,
	token: str | None = None,
	username: str | None = None,
	package: str | None = None,
	category: str | None = None,
	is_framework_source: bool = False,
	key_id: str | None = None,
	private_key: str | None = None,
	known_hosts: str | None = None,
) -> dict:
	"""Create (or reuse) an Apps record for any Git repository.

	The repository is contacted to confirm that it contains a Frappe app and to
	detect its package name, version, dependencies and Frappe requirement.
	"""
	_require_login()
	if not frappe.has_permission("Apps", "create"):
		frappe.throw(_("Not permitted to add app sources."), frappe.PermissionError)

	app_name = (app_name or "").strip()
	if not app_name or len(app_name) > 100:
		frappe.throw(_("App name is required (max 100 characters)."))
	try:
		repo = parse_repo_url(repo_url, allow_private_hosts=sources.allow_private_hosts())
		ref = validate_ref(ref or repo.ref_hint or "")
		ref_type = ref_type if ref_type in (REF_BRANCH, REF_TAG) else None
		if package:
			package = validate_app_name(scrub_app_name(package))
	except RepoValidationError as exc:
		frappe.throw(_(str(exc)))

	token = None if repo.is_ssh else (token or "").strip() or None
	private_source = bool(token or repo.is_ssh)
	doc = frappe.new_doc("Apps")
	doc.update(
		{
			"app_name": app_name,
			"repo_url": repo.url,
			"branch": ref,
			"ref_type": ref_type or REF_BRANCH,
			"is_public": 0 if private_source else 1,
			"pat_token": token,
			"auth_username": None if repo.is_ssh else (username or "").strip() or None,
			"enabled": 1,
			"order": 100,
		}
	)
	if repo.is_ssh:
		doc.update(_ssh_values(repo, key_id=key_id, private_key=private_key, known_hosts=known_hosts))
	meta = sources.inspect_app(doc, ref=ref, ref_type=ref_type, update_doc=False)
	if not meta.is_frappe_app:
		frappe.throw(_("The repository does not contain a thinkNXG application."))
	if meta.is_framework and not is_framework_source:
		frappe.throw(
			_(
				"This repository provides the framework itself. Add it as a framework source instead of an app."
			)
		)
	if package and meta.package and package != meta.package:
		frappe.throw(_("The repository provides the package '{0}', not '{1}'.").format(meta.package, package))

	existing = frappe.db.get_value(
		"Apps", {"repo_url": repo.url, "branch": ref, "owner": frappe.session.user}, "name"
	) or (
		frappe.db.get_value("Apps", {"repo_url": repo.url, "branch": ref, "is_public": 1}, "name")
		if not private_source
		else None
	)
	if existing:
		return {"app_reference_id": existing, "metadata": meta.as_dict(), "existing": True}

	if frappe.db.exists("Apps", app_name):
		app_name = f"{app_name} ({frappe.session.user.split('@')[0]}-{frappe.generate_hash(length=4)})"
		doc.app_name = app_name

	doc.update(
		{
			"scrubbed_name": meta.package,
			"ref_type": meta.ref_type or doc.ref_type,
			"app_category": category
			if category in catalog.APP_CATEGORIES and category != catalog.CATEGORY_FRAMEWORK
			else catalog.CATEGORY_CUSTOM,
			"publisher": repo.owner,
			"validation_status": "Valid",
			"last_validated_at": frappe.utils.now_datetime(),
			"detected_title": meta.title,
			"detected_version": meta.version,
			"resolved_commit": meta.commit,
			"frappe_requirement": meta.frappe_spec,
			"requires_python": meta.requires_python,
			"required_apps": "\n".join(meta.required_apps),
			"validation_message": "\n".join(meta.warnings)[:1000],
		}
	)
	doc.insert()
	if key_id:
		frappe.cache.delete_value(_pending_key_cache(key_id))
	return {"app_reference_id": doc.name, "metadata": meta.as_dict(), "existing": False}


@frappe.whitelist(methods=["POST"])
def register_custom_app(
	app_name: str,
	repo_url: str | None = None,
	branch: str | None = None,
	ref_type: str | None = None,
	token: str | None = None,
	username: str | None = None,
	package: str | None = None,
	is_framework_source: int = 0,
	github_url: str | None = None,
	personal_access_token: str | None = None,
	key_id: str | None = None,
	private_key: str | None = None,
	known_hosts: str | None = None,
	**kwargs,
) -> dict:
	"""Register a custom app (any Git host, branch or tag; optional token or SSH deploy key)."""
	try:
		result = register_app_source(
			app_name=app_name,
			repo_url=repo_url or github_url or kwargs.get("githubUrl"),
			ref=branch,
			ref_type=ref_type,
			token=token or personal_access_token,
			username=username,
			package=package,
			is_framework_source=bool(int(is_framework_source or 0)),
			key_id=key_id,
			private_key=private_key,
			known_hosts=known_hosts,
		)
		return {"status": "success", **result}
	except Exception as e:
		frappe.db.rollback()
		secrets = [token, personal_access_token, private_key]
		return {"status": "error", "message": redact(str(e), [s for s in secrets if s])}


@frappe.whitelist(methods=["POST"])
def delete_custom_app(app_reference_id: str) -> dict:
	"""Delete a custom app source created by the current user."""
	_require_login()
	try:
		doc = frappe.get_doc("Apps", app_reference_id)
		is_own_fork = doc.is_framework and doc.owner == frappe.session.user
		if doc.app_category != catalog.CATEGORY_CUSTOM and not is_own_fork:
			frappe.throw(_("Only custom app sources can be deleted here."))
		doc.check_permission("delete")
		if frappe.db.exists("App Install Item", {"app_name": doc.name, "parenttype": "thinkNXG Site"}) or (
			frappe.db.exists("thinkNXG Site", {"framework_app": doc.name, "docstatus": 1})
		):
			frappe.throw(_("This app is installed on a site and cannot be deleted."))
		frappe.delete_doc("Apps", doc.name)
		return {"status": "success"}
	except Exception as e:
		return {"status": "error", "message": redact(str(e))}


@frappe.whitelist()
def validate_repository(
	repo_url: str,
	ref: str | None = None,
	token: str | None = None,
	username: str | None = None,
	key_id: str | None = None,
	private_key: str | None = None,
	known_hosts: str | None = None,
) -> dict:
	"""Check a repository before registering it: reachability, refs and metadata."""
	_require_login()
	if not frappe.has_permission("Apps", "create"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	try:
		repo = parse_repo_url(repo_url, allow_private_hosts=sources.allow_private_hosts())
		if repo.is_ssh:
			creds = _ssh_credentials(
				_ssh_values(repo, key_id=key_id, private_key=private_key, known_hosts=known_hosts)
			)
		else:
			creds = (
				sources.Credentials(token=token.strip(), username=(username or "").strip() or None)
				if token
				else None
			)
		client = GitClient()
		refs = client.ls_remote(repo, creds)
		ref = validate_ref(ref or repo.ref_hint or refs.head or "")
		meta = client.fetch_metadata(repo, ref, creds)
		return {
			"ok": meta.is_frappe_app,
			"repo": {"url": repo.url, "host": repo.host, "owner": repo.owner, "name": repo.name},
			"ref": ref,
			"default_branch": refs.head,
			"branches": sorted(refs.branches)[:200],
			"tags": sort_tags(refs.tags)[:50],
			"metadata": meta.as_dict(),
			"message": _("Valid thinkNXG application")
			if meta.is_frappe_app and not meta.is_framework
			else (_("Framework source") if meta.is_framework else _("Not a thinkNXG application")),
		}
	except (RepoValidationError, GitOperationError) as exc:
		return {"ok": False, "message": redact(str(exc), [s for s in (token, private_key) if s])}


@frappe.whitelist()
def list_refs(app: str) -> dict:
	"""Branches and tags of a registered app source."""
	_require_login()
	doc = frappe.get_doc("Apps", app)
	doc.check_permission("read")
	sources.assert_can_use(doc)
	try:
		refs = GitClient().ls_remote(sources.parse_app_repo(doc), sources.get_credentials(doc))
	except (RepoValidationError, GitOperationError) as exc:
		return {"ok": False, "message": redact(str(exc))}
	return {
		"ok": True,
		"default_branch": refs.head,
		"branches": sorted(refs.branches)[:200],
		"tags": sort_tags(refs.tags)[:100],
	}


@frappe.whitelist()
def check_stack(
	frappe_version: str, framework_app: str | None = None, framework_ref: str | None = None, apps=None
) -> dict:
	"""Compatibility check for a framework + apps combination (no changes made)."""
	_require_login()
	apps = frappe.parse_json(apps) if isinstance(apps, str) else (apps or [])
	framework_app = framework_app or sources.get_default_framework_app()
	rows = []
	for app in apps:
		row = app if isinstance(app, dict) else {"app_name": app}
		doc = frappe.get_doc("Apps", row["app_name"])
		doc.check_permission("read")
		sources.assert_can_use(doc)
		rows.append({"app_name": doc.name, "ref": row.get("ref"), "ref_type": row.get("ref_type")})
	fw = frappe.get_doc("Apps", framework_app)
	fw.check_permission("read")
	sources.assert_can_use(fw)
	try:
		return sources.check_stack(
			frappe_version=frappe_version, framework_app=framework_app, framework_ref=framework_ref, apps=rows
		)
	except Exception as exc:
		return {"ok": False, "errors": [redact(str(exc))], "warnings": []}


# ---------------------------------------------------------------------------
# Sites: status, updates, backups, upgrades
# ---------------------------------------------------------------------------


def overview_labels(names):
	from thinknxg_deploy.thinknxg_deploy.utils.overview import server_labels

	return server_labels(names)


@frappe.whitelist()
def get_my_sites() -> list[dict]:
	"""Sites visible to the current user with their apps and maintenance state."""
	_require_login()
	sites = frappe.get_list(
		"thinkNXG Site",
		filters={"docstatus": ["<", 2]},
		fields=[
			"name",
			"site_url",
			"status",
			"server_name",
			"frappe_version",
			"framework_app",
			"framework_version_installed",
			"custom_image",
			"updates_available",
			"last_checked_for_updates",
			"last_backup_at",
			"last_upgrade",
			"modified",
		],
		order_by="modified desc",
		limit_page_length=200,
	)
	labels = overview_labels({s["server_name"] for s in sites if s.get("server_name")})
	for site in sites:
		site["server_label"] = labels.get(site["server_name"], site["server_name"])
		site["apps"] = frappe.get_all(
			"App Install Item",
			filters={"parent": site["name"], "parenttype": "thinkNXG Site"},
			fields=[
				"app_name",
				"ref_type",
				"ref",
				"installed_version",
				"resolved_commit",
				"update_available",
				"available_ref",
			],
			order_by="idx asc",
		)
		site["version_label"] = frappe.db.get_value("App Version", site["frappe_version"], "version")
		site["running_upgrade"] = frappe.db.get_value(
			"Site Upgrade",
			{"site": site["name"], "status": ("not in", ("Draft", "Completed", "Failed", "Rolled Back"))},
			"name",
		)
	return sites


@frappe.whitelist(methods=["POST"])
def check_site_updates(site: str) -> dict:
	try:
		return {"status": "success", **frappe.get_doc("thinkNXG Site", site).check_for_updates()}
	except Exception as e:
		return {"status": "error", "message": redact(str(e))}


@frappe.whitelist(methods=["POST"])
def backup_site(site: str) -> dict:
	try:
		return {"status": "success", **frappe.get_doc("thinkNXG Site", site).backup_now()}
	except Exception as e:
		return {"status": "error", "message": redact(str(e))}


@frappe.whitelist(methods=["POST"])
def migrate_site(site: str, take_backup: int = 1, restart: int = 1) -> dict:
	"""Run `bench migrate` on a deployed site in the background, optionally restarting its containers."""
	try:
		doc = frappe.get_doc("thinkNXG Site", site)
		return {"status": "success", **doc.migrate_now(take_backup=int(take_backup), restart=int(restart))}
	except Exception as e:
		return {"status": "error", "message": redact(str(e))}


@frappe.whitelist()
def get_migrate_status(site: str) -> dict:
	return frappe.get_doc("thinkNXG Site", site).migrate_status()


@frappe.whitelist(methods=["POST"])
def restart_site(site: str) -> dict:
	"""Restart the containers of a deployed site."""
	try:
		doc = frappe.get_doc("thinkNXG Site", site)
		if doc.status != "Deployed":
			return {"status": "error", "message": _("Only deployed sites can be restarted.")}
		result = doc.restart_site()
		ok = result.get("status") == 200
		return {"status": "success" if ok else "error", "message": result.get("message", "")}
	except Exception as e:
		return {"status": "error", "message": redact(str(e))}


def _site_call(site: str, method: str, **kwargs) -> dict:
	"""Run a site action for the web UI: errors come back as a message, never as a traceback."""
	try:
		return getattr(frappe.get_doc("thinkNXG Site", site), method)(**kwargs)
	except frappe.PermissionError:
		raise
	except Exception as e:
		frappe.db.rollback()
		message = redact(frappe.utils.strip_html(frappe.utils.cstr(e)))[:500]
		return {"status": "error", "message": message}


@frappe.whitelist()
def ssl_prerequisites(site: str) -> dict:
	return _site_call(site, "ssl_prerequisites")


@frappe.whitelist()
def ssl_check_certificate(site: str) -> dict:
	return _site_call(site, "ssl_check_certificate")


@frappe.whitelist(methods=["POST"])
def set_site_ssl(site: str, enable: int = 1, skip_checks: int = 0) -> dict:
	frappe.only_for("System Manager")
	return _site_call(site, "set_ssl", enable=enable, skip_checks=skip_checks)


@frappe.whitelist()
def ssl_diagnostics(site: str) -> dict:
	return _site_call(site, "ssl_diagnostics")


@frappe.whitelist(methods=["POST"])
def set_certificate_email(server: str, email: str) -> dict:
	frappe.only_for("System Manager")
	from thinknxg_deploy.thinknxg_deploy.doctype.server.server import set_certificate_email as run

	try:
		return run(server, email)
	except frappe.PermissionError:
		raise
	except Exception as e:
		frappe.db.rollback()
		return {"status": "error", "message": redact(frappe.utils.strip_html(frappe.utils.cstr(e)))[:500]}


@frappe.whitelist()
def resource_profiles() -> list[dict]:
	from thinknxg_deploy.stack import resources

	return [{"name": n, "summary": resources.PROFILES[n]["summary"]} for n in resources.profile_names()]


@frappe.whitelist(methods=["POST"])
def set_resource_profile(site: str, profile: str) -> dict:
	frappe.only_for("System Manager")
	return _site_call(site, "set_resource_profile", profile=profile)


@frappe.whitelist()
def resource_profile_status(site: str) -> dict:
	return _site_call(site, "resource_profile_status")


PASSWORD_MIN, PASSWORD_MAX = 12, 128


def check_new_password(password: str, confirm: str) -> str | None:
	"""Why a new Administrator password is not acceptable, or None."""
	if not password or password != confirm:
		return _("The two passwords do not match.")
	if not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
		return _("The password needs {0} to {1} characters.").format(PASSWORD_MIN, PASSWORD_MAX)
	if any(c in password for c in "\n\r\x00") or password != password.strip():
		return _("The password cannot start or end with a space or contain line breaks.")
	if not (
		re.search(r"[a-z]", password) and re.search(r"[A-Z]", password) and re.search(r"[0-9]", password)
	):
		return _("Use lower case letters, upper case letters and digits.")
	return None


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=10, seconds=600)
def change_admin_password(site: str, new_password: str, confirm_password: str) -> dict:
	"""Set the Administrator password of a deployed site (System Manager only).

	The password is sent over TLS in the request body, handed to the site without ever appearing
	in a command line or log, and is never returned. A generated password is created in the
	browser, so it is not known to the server before it is chosen."""
	frappe.only_for("System Manager")
	doc = frappe.get_doc("thinkNXG Site", site)
	doc.check_permission("write")
	secrets = [new_password, confirm_password]
	for key in ("new_password", "confirm_password"):  # keep it out of anything that logs the request
		if key in frappe.local.form_dict:
			frappe.local.form_dict[key] = ""
	try:
		problem = check_new_password(new_password, confirm_password)
		if problem:
			return {"status": "error", "message": problem}
		doc.set_admin_password(new_password)
	except Exception as e:
		frappe.db.rollback()
		return {"status": "error", "message": redact(frappe.utils.cstr(e), secrets)[:500]}
	doc.add_comment("Info", _("Administrator password changed by {0}.").format(frappe.session.user))
	frappe.db.commit()
	return {"status": "success", "message": _("The Administrator password was changed.")}


@frappe.whitelist(methods=["POST"])
def start_site_upgrade(
	site: str,
	apps=None,
	include_framework: int = 0,
	framework_target_ref: str | None = None,
	targets=None,
	take_backup: int = 1,
	auto_rollback: int = 1,
	dry_run: int = 0,
) -> dict:
	"""Create a Site Upgrade, run the pre-flight checks and (unless dry_run) start it.

	``apps``: app names to upgrade (empty = all); ``targets``: {app_name: {"ref", "ref_type"}}
	to move apps to another branch or tag.
	"""
	try:
		apps = frappe.parse_json(apps) if isinstance(apps, str) else (apps or [])
		targets = frappe.parse_json(targets) if isinstance(targets, str) else (targets or {})
		doc = frappe.get_doc("thinkNXG Site", site)
		name = doc.create_upgrade(apps=apps, include_framework=int(include_framework))
		upgrade = frappe.get_doc("Site Upgrade", name)
		upgrade.take_backup = int(take_backup)
		upgrade.auto_rollback = int(auto_rollback)
		if framework_target_ref:
			upgrade.framework_target_ref = framework_target_ref
		for row in upgrade.apps:
			target = targets.get(row.app_name)
			if target and row.upgrade:
				row.target_ref = target.get("ref") or row.target_ref
				row.target_ref_type = target.get("ref_type") or row.target_ref_type
		upgrade.save()
		report = upgrade.run_checks()
		if not report.get("ok") or int(dry_run):
			return {"status": "checked", "upgrade": name, "report": report}
		upgrade.reload()
		upgrade.start()
		return {"status": "queued", "upgrade": name, "report": report}
	except Exception as e:
		frappe.db.rollback()
		return {"status": "error", "message": redact(str(e))}


@frappe.whitelist()
def get_upgrade_status(upgrade: str) -> dict:
	doc = frappe.get_doc("Site Upgrade", upgrade)
	doc.check_permission("read")
	return {
		"name": doc.name,
		"site": doc.site,
		"status": doc.status,
		"log": doc.upgrade_log or "",
		"backup_path": doc.backup_path,
		"from_image": doc.from_image,
		"to_image": doc.to_image,
	}


# ---------------------------------------------------------------------------
# Deployment runs: timeline, history, retry / resume / pause / cancel / redeploy
# ---------------------------------------------------------------------------


def _run_api(fn, *args, **kwargs) -> dict:
	"""Errors come back as a short message, never as a traceback or a secret."""
	try:
		return fn(*args, **kwargs)
	except frappe.PermissionError:
		raise
	except Exception as e:
		frappe.db.rollback()
		return {"status": "error", "message": redact(frappe.utils.strip_html(frappe.utils.cstr(e)))[:500]}


@frappe.whitelist()
def deployment_history(site: str):
	from thinknxg_deploy.thinknxg_deploy.doctype.deployment_run import deployment_run as runs

	try:
		return runs.history(site)
	except frappe.PermissionError:
		raise
	except Exception as e:
		frappe.log_error(redact(frappe.get_traceback()), "Deployment history failed")
		return {"status": "error", "message": redact(frappe.utils.strip_html(frappe.utils.cstr(e)))[:500]}


@frappe.whitelist()
def deployment_timeline(run: str) -> dict:
	from thinknxg_deploy.thinknxg_deploy.doctype.deployment_run import deployment_run as runs

	try:
		return runs.timeline(run)
	except frappe.PermissionError:
		raise
	except Exception as e:
		frappe.log_error(redact(frappe.get_traceback()), "Deployment timeline failed")
		return {"status": "error", "message": redact(frappe.utils.strip_html(frappe.utils.cstr(e)))[:500]}


@frappe.whitelist(methods=["POST"])
def deployment_action(
	action: str, run: str | None = None, site: str | None = None, mode: str | None = None
) -> dict:
	"""action: retry | resume | pause | cancel | redeploy (mode Resume or Fresh)."""
	from thinknxg_deploy.thinknxg_deploy.doctype.deployment_run import deployment_run as runs

	if action == "retry" and run:
		return _run_api(runs.retry_failed_stage, run)
	if action == "resume" and run:
		return _run_api(runs.resume, run)
	if action == "pause" and run:
		return _run_api(runs.request_pause, run)
	if action == "cancel" and run:
		return _run_api(runs.request_cancel, run)
	if action == "redeploy" and site:
		return _run_api(runs.redeploy, site, mode or "Resume", run)
	frappe.throw(_("Unknown action."))
