"""Import every Frappe app of a Git organisation into the catalog.

An ``App Catalog Source`` names an organisation (by default ``thinknxg`` on
GitHub). A sync lists its repositories through the host's API, checks each one
with git, and adds the real Frappe apps as ``Apps`` records:

* only repositories that contain a Frappe app are added; others are reported;
* a repository already in the catalog from elsewhere is left untouched;
* apps imported earlier are refreshed (detected metadata, new version
  branches), but the branch, name, enabled flag and anything else an operator
  changed are never overwritten;
* the branch per framework version is the repository's ``version-<major>``
  branch when it has one.

Repository access runs in worker threads (git only); all database work stays
in the job's own thread.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import frappe
from frappe import _

from thinknxg_deploy.stack import catalog, discovery
from thinknxg_deploy.stack.gitrepo import (
	REF_BRANCH,
	Credentials,
	GitClient,
	GitOperationError,
	RepoValidationError,
	parse_repo_url,
)
from thinknxg_deploy.stack.redact import redact
from thinknxg_deploy.thinknxg_deploy.utils import sources

MAX_WORKERS = 6
DOCTYPE = "App Catalog Source"

# Status of a repository without an app (website, mobile app, docs).
NOT_AN_APP = "Not an App"


def spec_of(doc) -> discovery.CatalogSourceSpec:
	return discovery.CatalogSourceSpec(
		provider=doc.provider,
		namespace=doc.namespace,
		host=doc.host or "",
		include_forks=bool(doc.include_forks),
		include_archived=bool(doc.include_archived),
		include_private=bool(doc.include_private),
		exclude=tuple((doc.exclude_repositories or "").splitlines()),
	)


def _token(doc) -> str | None:
	if not doc.include_private:
		return None
	return doc.get_password("access_token", raise_exception=False) or None


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------


def enqueue_sync(source_name: str) -> None:
	frappe.db.set_value(DOCTYPE, source_name, "sync_status", "Queued", update_modified=False)
	frappe.enqueue(
		"thinknxg_deploy.thinknxg_deploy.utils.catalog_sync.sync_source",
		queue="long",
		timeout=60 * 60,
		job_id=f"thinknxg-catalog-sync::{source_name}",
		deduplicate=True,
		enqueue_after_commit=True,
		source_name=source_name,
	)


def sync_due_sources() -> None:
	"""Daily scheduler entry: sync every enabled source with daily sync on."""
	for name in frappe.get_all(DOCTYPE, filters={"enabled": 1, "auto_sync": 1}, pluck="name"):
		enqueue_sync(name)


def enqueue_initial_syncs() -> None:
	"""After install / migrate: sync sources that were never synced."""
	if frappe.flags.in_test:
		return
	for name in frappe.get_all(DOCTYPE, filters={"enabled": 1, "sync_status": "Not Synced"}, pluck="name"):
		enqueue_sync(name)


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


def sync_source(source_name: str, *, client: GitClient | None = None, fetch=None) -> dict:
	doc = frappe.get_doc(DOCTYPE, source_name)
	if not doc.enabled:
		return {"skipped": True}
	doc.db_set("sync_status", "Running", update_modified=False)
	frappe.db.commit()
	token = _token(doc)
	secrets = [token] if token else []
	try:
		repos = discovery.list_repositories(
			spec_of(doc),
			token=token,
			username=doc.auth_username or None,
			allow_private_hosts=sources.allow_private_hosts(),
			**({"fetch": fetch} if fetch else {}),
		)
		rows = _import(doc, repos, token, client or GitClient())
	except Exception as exc:
		frappe.db.rollback()
		message = redact(str(exc), secrets)
		doc.reload()
		doc.db_set(
			{
				"sync_status": "Failed",
				"last_synced_at": frappe.utils.now_datetime(),
				"sync_summary": message[:1000],
			},
			update_modified=False,
		)
		frappe.db.commit()
		frappe.log_error(message, _("App catalog sync failed: {0}").format(source_name))
		return {"ok": False, "message": message}

	counts = {}
	for row in rows:
		counts[row["status"]] = counts.get(row["status"], 0) + 1
	summary = _("{0} repositories checked: {1}").format(
		len(rows), ", ".join(f"{n} {status.lower()}" for status, n in sorted(counts.items())) or "-"
	)
	doc.reload()
	doc.set("repositories", [])
	for row in rows:
		doc.append("repositories", row)
	doc.sync_status = "Synced"
	doc.last_synced_at = frappe.utils.now_datetime()
	doc.sync_summary = summary
	doc.flags.ignore_permissions = True
	doc.save()
	frappe.db.commit()
	return {"ok": True, "summary": summary, "counts": counts}


def _inspect(job):
	"""Worker thread: git only."""
	repo_info, repo, creds, client, versions, default_version = job
	try:
		refs = client.ls_remote(repo, creds)
		default, version_refs = discovery.choose_refs(
			refs, versions, default_version, repo_info.default_branch
		)
		if not default:
			return job, None, None, {}, _("The repository has no branches.")
		meta = client.fetch_metadata(repo, default, creds, ref_type=REF_BRANCH)
		return job, meta, default, version_refs, None
	except (GitOperationError, RepoValidationError) as exc:
		return job, None, None, {}, redact(str(exc), creds.secrets() if creds else None)


def _import(doc, repos, token, client) -> list[dict]:
	versions = frappe.get_all("App Version", filters={"enabled": 1}, pluck="name")
	default_version = sources.get_default_version_name()
	existing = {
		r.repo_url.rstrip("/").lower(): r
		for r in frappe.get_all("Apps", fields=["name", "repo_url", "catalog_source"])
		if r.repo_url
	}

	jobs, rows = [], []
	for info in repos:
		try:
			repo = parse_repo_url(info.web_url, allow_private_hosts=sources.allow_private_hosts())
		except RepoValidationError as exc:
			rows.append(_row(info, "Error", message=str(exc)))
			continue
		creds = (
			Credentials(token=token, username=doc.auth_username or None) if info.private and token else None
		)
		jobs.append((info, repo, creds, client, versions, default_version))

	with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
		results = list(pool.map(_inspect, jobs))

	for (info, repo, creds, *_rest), meta, branch, version_refs, error in results:
		if error:
			rows.append(_row(info, "Error", repo_url=repo.url, message=error))
			continue
		if not meta.is_frappe_app:
			rows.append(_row(info, NOT_AN_APP, repo_url=repo.url, branch=branch))
			continue
		current = existing.get(repo.url.lower())
		try:
			if current and current.catalog_source != doc.name:
				rows.append(_row(info, "Already in Catalog", repo_url=repo.url, app=current.name))
			elif current:
				_refresh(current.name, meta, branch, version_refs)
				rows.append(_row(info, "Updated", repo_url=repo.url, app=current.name, branch=branch))
			else:
				name = _create(doc, info, repo, creds, meta, branch, version_refs)
				existing[repo.url.lower()] = frappe._dict(name=name, catalog_source=doc.name)
				rows.append(_row(info, "Imported", repo_url=repo.url, app=name, branch=branch))
		except Exception as exc:
			frappe.db.rollback()
			rows.append(
				_row(info, "Error", repo_url=repo.url, message=redact(str(exc), [token] if token else []))
			)
	return rows


def _row(info, status, *, repo_url=None, app=None, branch=None, message=None) -> dict:
	return {
		"repository": info.name[:140],
		"status": status,
		"repo_url": repo_url or info.web_url,
		"app": app,
		"branch": branch,
		"message": (message or "")[:1000] or None,
	}


def _unique_app_name(title: str, repo_name: str) -> str:
	for candidate in (title, f"{title} ({repo_name})"):
		if candidate and not frappe.db.exists("Apps", candidate):
			return candidate[:140]
	return f"{title} ({repo_name}-{frappe.generate_hash(length=4)})"[:140]


def _metadata_values(meta) -> dict:
	return {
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


def _create(doc, info, repo, creds, meta, branch, version_refs) -> str:
	app = frappe.new_doc("Apps")
	app.update(
		{
			"app_name": _unique_app_name(discovery.display_name(info.name, meta.title), info.name),
			"scrubbed_name": meta.package,
			"app_category": catalog.CATEGORY_FRAMEWORK if meta.is_framework else doc.app_category,
			"publisher": doc.publisher or doc.namespace,
			"repo_url": repo.url,
			"ref_type": REF_BRANCH,
			"branch": branch,
			"enabled": 1,
			"is_public": 0 if creds else 1,
			"pat_token": creds.token if creds else None,
			"auth_username": creds.username if creds else None,
			"order": 200,
			"catalog_source": doc.name,
			**_metadata_values(meta),
		}
	)
	for version, ref in version_refs.items():
		app.append("version_refs", {"frappe_version": version, "ref_type": REF_BRANCH, "ref": ref})
	app.flags.skip_dns_check = True  # the URL was validated (with DNS) above
	app.insert(ignore_permissions=True)
	return app.name


def _refresh(name, meta, branch, version_refs) -> None:
	"""Refresh an app this source imported earlier, keeping operator changes."""
	app = frappe.get_doc("Apps", name)
	known = {row.frappe_version for row in app.get("version_refs") or []}
	added = False
	for version, ref in version_refs.items():
		if version not in known:
			app.append("version_refs", {"frappe_version": version, "ref_type": REF_BRANCH, "ref": ref})
			added = True
	if added:
		app.flags.skip_dns_check = True
		app.save(ignore_permissions=True)
	if app.branch == branch:
		app.db_set(_metadata_values(meta), update_modified=False)
