"""Frappe-aware glue between the Apps / App Version doctypes and the stack library.

Repository handling is vendor-neutral: any HTTPS or SSH Git host is accepted and the
type of an application (framework, app, dependencies) is detected from the
repository itself, never from the organisation that owns it.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import frappe
from frappe import _

from thinknxg_deploy.stack import catalog
from thinknxg_deploy.stack.gitrepo import (
	REF_BRANCH,
	AppMetadata,
	Credentials,
	GitClient,
	GitOperationError,
	RepoValidationError,
	authenticated_url,
	parse_repo_url,
	validate_ref,
)
from thinknxg_deploy.stack.planner import plan_stack
from thinknxg_deploy.stack.redact import redact
from thinknxg_deploy.stack.sshbuild import SSHBundle

AUTH_TOKEN = "Access Token"
AUTH_SSH = "SSH Deploy Key"

MAX_PARALLEL_LOOKUPS = 6


# ---------------------------------------------------------------------------
# Settings / versions
# ---------------------------------------------------------------------------


def allow_private_hosts() -> bool:
	"""Self-hosted Git servers on a private network must be enabled explicitly
	(``bench set-config -g thinknxg_allow_private_git_hosts 1``)."""
	return bool(frappe.conf.get("thinknxg_allow_private_git_hosts"))


def get_version(name: str | None = None):
	"""Return the App Version document (falls back to the default version)."""
	name = name or get_default_version_name()
	if not frappe.db.exists("App Version", name):
		frappe.throw(_("thinkNXG version {0} is not configured.").format(name))
	doc = frappe.get_cached_doc("App Version", name)
	if not doc.enabled:
		frappe.throw(_("thinkNXG version {0} is disabled.").format(doc.version))
	return doc


def sort_by_catalog_order(names_or_rows: list, name_key: str = "name", label_key: str | None = "app_name"):
	"""Sort Apps names (or rows) by their ``order`` field, then by label.

	``order`` is a reserved SQL word. Frappe v16's query builder rejects it
	backtick-quoted in ``order_by`` and v15 needs it quoted, so the column is
	read through ``frappe.qb`` (which quotes identifiers itself) and the sort
	happens here. The column is built with pypika's ``Field``: Frappe replaces pypika's
	"field" method with a plain column of that name, so calling it fails on a
	real bench.
	"""
	from pypika.terms import Field

	apps = frappe.qb.DocType("Apps")
	rows = frappe.qb.from_(apps).select(apps.name, Field("order", table=apps), apps.app_name).run()
	rank = {name: (order or 0, (label or "").lower()) for name, order, label in rows}

	def key(entry):
		if isinstance(entry, str):
			return rank.get(entry, (0, entry.lower()))
		name = entry.get(name_key)
		order, label = rank.get(name, (0, ""))
		if label_key and entry.get(label_key):
			label = str(entry.get(label_key)).lower()
		return (order, label)

	return sorted(names_or_rows, key=key)


def get_default_version_name() -> str:
	return (
		frappe.db.get_value("App Version", {"is_default": 1, "enabled": 1}, "name")
		or (
			frappe.db.exists("App Version", catalog.DEFAULT_FRAMEWORK_VERSION)
			and catalog.DEFAULT_FRAMEWORK_VERSION
		)
		or frappe.db.get_value("App Version", {"enabled": 1}, "name", order_by="major desc")
	)


# Framework source preselected for new sites and images, in order of preference.
DEFAULT_FRAMEWORK_PREFERENCE = ("thinkNXG", "Frappe")


def get_default_framework_app() -> str | None:
	"""thinkNXG Framework when available, then upstream, then any other framework source."""
	for name in DEFAULT_FRAMEWORK_PREFERENCE:
		if frappe.db.get_value("Apps", {"is_framework": 1, "enabled": 1, "name": name}):
			return name
	return frappe.db.get_value("Apps", {"is_framework": 1, "enabled": 1}, "name", order_by="creation asc")


# ---------------------------------------------------------------------------
# Apps
# ---------------------------------------------------------------------------


def parse_app_repo(app_doc, *, resolve: bool = True):
	try:
		return parse_repo_url(app_doc.repo_url, allow_private_hosts=allow_private_hosts(), resolve=resolve)
	except RepoValidationError as exc:
		frappe.throw(
			_("{0}: {1}").format(app_doc.name or app_doc.app_name, _(str(exc))), title=_("Invalid Repository")
		)


def assert_can_use(app_doc) -> None:
	"""Private sources (with stored credentials) are usable only by their owner
	or a System Manager; public sources by anyone who can read them."""
	if app_doc.is_public:
		return
	user = frappe.session.user
	if user == "Administrator" or app_doc.owner == user or "System Manager" in frappe.get_roles(user):
		return
	frappe.throw(
		_("You are not permitted to use the private app source {0}.").format(app_doc.name),
		frappe.PermissionError,
	)


def get_ssh_private_key(app_doc) -> str | None:
	"""Decrypted deploy key (stored encrypted with the site's encryption key)."""
	from frappe.utils.password import decrypt

	stored = app_doc.get("ssh_private_key_encrypted")
	if not stored:
		return None
	try:
		return decrypt(stored, key="Apps.ssh_private_key")
	except Exception:
		frappe.throw(_("The deploy key of {0} cannot be decrypted. Set it again.").format(app_doc.name))


def deploy_key_values(private_key: str, comment: str | None = None) -> dict:
	"""Validate a private key and return the Apps field values that store it."""
	from frappe.utils.password import encrypt

	from thinknxg_deploy.stack.sshkeys import load_private_key, public_key_fingerprint

	private, public = load_private_key(private_key, comment)
	return {
		"ssh_private_key_encrypted": encrypt(private),
		"ssh_public_key": public,
		"ssh_key_fingerprint": public_key_fingerprint(public),
	}


def new_deploy_key_values(comment: str) -> dict:
	from thinknxg_deploy.stack.sshkeys import generate_deploy_key

	private, _public = generate_deploy_key(comment)
	return deploy_key_values(private, comment)


def known_hosts_values(known_hosts: str, repo) -> dict:
	from thinknxg_deploy.stack.sshkeys import host_key_fingerprints, validate_known_hosts

	known_hosts = validate_known_hosts(known_hosts, repo.host, repo.port)
	return {
		"ssh_known_hosts": known_hosts,
		"ssh_host_fingerprints": "\n".join(host_key_fingerprints(known_hosts)),
	}


def uses_ssh(app_doc) -> bool:
	return (app_doc.repo_url or "").startswith("ssh://") or (
		"@" in (app_doc.repo_url or "") and "://" not in (app_doc.repo_url or "")
	)


def get_credentials(app_doc) -> Credentials | None:
	if uses_ssh(app_doc):
		key = get_ssh_private_key(app_doc)
		return Credentials(ssh_private_key=key, known_hosts=app_doc.ssh_known_hosts or None) if key else None
	if app_doc.is_public:
		return None
	token = None
	if app_doc.name and not app_doc.is_new():
		token = app_doc.get_password("pat_token", raise_exception=False)
	token = token or (app_doc.pat_token if app_doc.pat_token and set(app_doc.pat_token) != {"*"} else None)
	return Credentials(token=token, username=app_doc.auth_username or None) if token else None


def ref_for_version(app_doc, version: str | None) -> tuple[str, str]:
	"""The (ref_type, ref) an app should use for a Frappe version."""
	for row in app_doc.get("version_refs") or []:
		if version and row.frappe_version == version:
			return row.ref_type or REF_BRANCH, row.ref
	return app_doc.ref_type or REF_BRANCH, app_doc.branch


def inspect_app(
	app_doc, *, ref: str | None = None, ref_type: str | None = None, update_doc: bool = True
) -> AppMetadata:
	"""Fetch metadata for an app at a ref; records the result on the Apps document."""
	repo = parse_app_repo(app_doc)
	ref = validate_ref(ref or app_doc.branch)
	try:
		meta = GitClient().fetch_metadata(repo, ref, get_credentials(app_doc), ref_type=ref_type)
	except (GitOperationError, RepoValidationError) as exc:
		if update_doc and not app_doc.is_new():
			_store_validation(app_doc, None, str(exc))
		raise
	if update_doc and not app_doc.is_new() and ref == app_doc.branch:
		_store_validation(app_doc, meta, None)
	return meta


def _store_validation(app_doc, meta: AppMetadata | None, error: str | None) -> None:
	values = {"last_validated_at": frappe.utils.now_datetime()}
	if meta is None:
		values.update({"validation_status": "Invalid", "validation_message": redact(error)[:1000]})
	else:
		problems = []
		if not meta.is_frappe_app:
			problems.append(_("Repository does not contain a thinkNXG application."))
		values.update(
			{
				"validation_status": "Invalid" if problems else "Valid",
				"validation_message": "\n".join(problems + meta.warnings)[:1000],
				"detected_title": meta.title,
				"detected_version": meta.version,
				"resolved_commit": meta.commit,
				"frappe_requirement": meta.frappe_spec,
				"requires_python": meta.requires_python,
				"required_apps": "\n".join(meta.required_apps),
				"is_framework": int(meta.is_framework),
			}
		)
		if meta.package and not app_doc.scrubbed_name:
			values["scrubbed_name"] = meta.package
	app_doc.db_set(values, update_modified=False)


# ---------------------------------------------------------------------------
# Stack checks
# ---------------------------------------------------------------------------


def _lookup(job):
	"""Runs in a worker thread: only git I/O, no database access."""
	_app_doc, repo, credentials, ref_type, ref = job
	try:
		return job, GitClient().fetch_metadata(repo, validate_ref(ref), credentials, ref_type=ref_type), None
	except Exception as exc:  # collected and reported per app
		return job, None, redact(str(exc), credentials.secrets() if credentials else None)


def _job(app_doc, ref_type, ref):
	# Resolve URL + credentials in the request thread (needs the database).
	return (app_doc, parse_app_repo(app_doc), get_credentials(app_doc), ref_type, ref)


def check_stack(
	*,
	frappe_version: str,
	framework_app: str,
	framework_ref: str | None = None,
	apps: list[dict],
) -> dict:
	"""Validate a framework + apps combination before installation or upgrade.

	``apps``: list of {"app_name": <Apps name>, "ref_type": ..., "ref": ...}.
	Returns a JSON-serialisable report with resolved commits and install order.
	"""
	version = get_version(frappe_version)
	fw_doc = frappe.get_doc("Apps", framework_app)
	fw_ref_type, default_fw_ref = ref_for_version(fw_doc, version.name)
	fw_ref = framework_ref or default_fw_ref

	jobs = [_job(fw_doc, fw_ref_type if not framework_ref else None, fw_ref)]
	app_docs = {}
	for row in apps:
		app_doc = frappe.get_doc("Apps", row["app_name"])
		if not app_doc.enabled:
			frappe.throw(_("App {0} is disabled.").format(app_doc.name))
		default_type, default_ref = ref_for_version(app_doc, version.name)
		ref = row.get("ref") or default_ref
		ref_type = row.get("ref_type") or (default_type if not row.get("ref") else None)
		app_docs[app_doc.name] = app_doc
		jobs.append(_job(app_doc, ref_type, ref))

	with ThreadPoolExecutor(max_workers=MAX_PARALLEL_LOOKUPS) as pool:
		results = list(pool.map(_lookup, jobs))

	(_fw_job, fw_meta, fw_error), *app_results = results
	lookup_errors = []
	if fw_error:
		lookup_errors.append(f"{fw_doc.name}: {fw_error}")
		fw_meta = AppMetadata(is_framework=fw_doc.is_framework, package="frappe")

	metas: dict[str, AppMetadata] = {}
	refs: dict[str, dict] = {}
	for (app_doc, _repo, _creds, _ref_type, ref), meta, error in app_results:
		if error:
			lookup_errors.append(f"{app_doc.name}: {error}")
			continue
		metas[app_doc.name] = meta
		refs[app_doc.name] = {"ref": ref, "ref_type": meta.ref_type, "commit": meta.commit}

	report = plan_stack(
		framework_major=version.major,
		framework=fw_meta,
		framework_label=fw_doc.name,
		apps=metas,
		orders={name: (doc.order if doc.order is not None else 999) for name, doc in app_docs.items()},
		python_version=version.python_version,
	)
	for error in lookup_errors:
		report.error(error)

	package_to_app = {meta.package: name for name, meta in metas.items()}
	result = report.as_dict()
	result.update(
		{
			"frappe_version": version.name,
			"framework": {
				"app_name": fw_doc.name,
				"repo_url": fw_doc.repo_url,
				"ref": fw_ref,
				"ref_type": fw_meta.ref_type,
				"commit": fw_meta.commit,
				"title": fw_meta.title,
				"version": fw_meta.version,
			},
			"refs": refs,
			"ordered_apps": [package_to_app[p] for p in report.install_order if p in package_to_app],
		}
	)
	return result


def _build_url(app_doc, with_credentials: bool, ssh_bundle: SSHBundle | None) -> str:
	repo = parse_app_repo(app_doc, resolve=False)
	if not with_credentials:
		return repo.url
	credentials = get_credentials(app_doc)
	if repo.is_ssh:
		if ssh_bundle is None:
			frappe.throw(_("{0} uses SSH; the build needs an SSH bundle.").format(app_doc.name))
		try:
			return ssh_bundle.add(app_doc.scrubbed_name or app_doc.name, repo, credentials)
		except RepoValidationError as exc:
			frappe.throw(_(str(exc)), title=_("Deploy Key Missing"))
	return authenticated_url(repo, credentials)


def build_apps_json(
	rows: list[dict], *, with_credentials: bool, ssh_bundle: SSHBundle | None = None
) -> list[dict]:
	"""frappe_docker / bench apps.json entries, in install order.

	rows: [{"app_name", "ref", "commit", "pin_commit"}]. With ``with_credentials``
	the clone URLs contain the access token, and SSH sources are registered in
	``ssh_bundle`` with their deploy keys; such output must only ever be handed
	to the build as a secret.
	"""
	entries = []
	for row in rows:
		app_doc = frappe.get_cached_doc("Apps", row["app_name"])
		url = _build_url(app_doc, with_credentials, ssh_bundle)
		entry = {"url": url, "branch": row["ref"]}
		if row.get("pin_commit") and row.get("commit"):
			entry["commit"] = row["commit"]
		entries.append(entry)
	return entries


def framework_build_source(
	framework_app: str, *, with_credentials: bool, ssh_bundle: SSHBundle | None = None
) -> str:
	return _build_url(frappe.get_cached_doc("Apps", framework_app), with_credentials, ssh_bundle)


def dumps(value) -> str:
	return json.dumps(value, indent=2, sort_keys=False, default=str)
