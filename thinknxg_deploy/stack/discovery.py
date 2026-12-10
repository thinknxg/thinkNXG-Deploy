"""Discover the repositories of a Git organisation, group or workspace.

A *catalog source* (for example the ``thinknxg`` organisation on GitHub) is
listed through the host's REST API; every repository found is then checked
with :class:`~thinknxg_deploy.stack.gitrepo.GitClient` and only real Frappe
applications are added to the catalog. Nothing here depends on Frappe.

Supported hosts: GitHub (and GitHub Enterprise), GitLab, Gitea / Forgejo and
Bitbucket Cloud. Ownership never decides whether an app is valid; it only says
where to look.
"""

from __future__ import annotations

import fnmatch
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from .gitrepo import REF_BRANCH, RemoteRefs, RepoValidationError, _check_host_allowed

PROVIDER_GITHUB = "GitHub"
PROVIDER_GITLAB = "GitLab"
PROVIDER_GITEA = "Gitea"
PROVIDER_BITBUCKET = "Bitbucket"
PROVIDERS = (PROVIDER_GITHUB, PROVIDER_GITLAB, PROVIDER_GITEA, PROVIDER_BITBUCKET)

MAX_PAGES = 30
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
TIMEOUT = 30

_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}(/[A-Za-z0-9][A-Za-z0-9._-]{0,99}){0,5}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}(:\d{1,5})?$")


class DiscoveryError(RepoValidationError):
	"""The organisation could not be listed (bad settings, access, network)."""


@dataclass(frozen=True)
class CatalogSourceSpec:
	provider: str
	namespace: str
	host: str = ""
	include_forks: bool = True
	include_archived: bool = False
	include_private: bool = False
	exclude: tuple[str, ...] = ()


@dataclass(frozen=True)
class DiscoveredRepo:
	name: str
	web_url: str
	default_branch: str | None = None
	private: bool = False
	fork: bool = False
	archived: bool = False
	description: str = ""


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


class _SameHostRedirects(urllib.request.HTTPRedirectHandler):
	"""Follow redirects only to HTTPS on the same host; the auth header is
	added as an unredirected header, so it is never replayed anyway."""

	def redirect_request(self, req, fp, code, msg, headers, newurl):
		old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
		if new.scheme != "https" or new.hostname != old.hostname:
			raise DiscoveryError(f"The Git host redirected to another site ({new.hostname}); not followed.")
		return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_get_json(url: str, headers: dict[str, str]) -> tuple[object, dict[str, str]]:
	"""GET a JSON document. Returns (data, response headers)."""
	if not url.startswith("https://"):
		raise DiscoveryError("Only HTTPS API endpoints are used.")
	request = urllib.request.Request(
		url, headers={"Accept": "application/json", "User-Agent": "thinknxg-deploy"}
	)
	for key, value in headers.items():
		request.add_unredirected_header(key, value)
	opener = urllib.request.build_opener(_SameHostRedirects)
	try:
		with opener.open(request, timeout=TIMEOUT) as response:
			body = response.read(MAX_RESPONSE_BYTES + 1)
			if len(body) > MAX_RESPONSE_BYTES:
				raise DiscoveryError("The Git host returned an unexpectedly large response.")
			return json.loads(body.decode("utf-8")), {k.lower(): v for k, v in response.headers.items()}
	except urllib.error.HTTPError as exc:
		if exc.code == 404:
			raise _NotFound(url) from None
		if exc.code in (401, 403):
			raise DiscoveryError(
				"The Git host refused access (HTTP %s). Check the access token, or the API rate limit."
				% exc.code
			) from None
		raise DiscoveryError(f"The Git host answered HTTP {exc.code}.") from None
	except urllib.error.URLError as exc:
		raise DiscoveryError(f"The Git host could not be reached: {exc.reason}") from None
	except ValueError as exc:
		raise DiscoveryError("The Git host returned a response that is not JSON.") from exc


class _NotFound(DiscoveryError):
	pass


Fetch = Callable[[str, dict[str, str]], tuple[object, dict[str, str]]]


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


def validate_spec(
	spec: CatalogSourceSpec, *, allow_private_hosts: bool = False, resolve: bool = True
) -> CatalogSourceSpec:
	if spec.provider not in PROVIDERS:
		raise DiscoveryError(f"Unsupported provider '{spec.provider}'.")
	namespace = (spec.namespace or "").strip().strip("/")
	if not _NAMESPACE_RE.match(namespace) or ".." in namespace:
		raise DiscoveryError("Organisation / group name contains invalid characters.")
	if "/" in namespace and spec.provider != PROVIDER_GITLAB:
		raise DiscoveryError("Only GitLab groups can have sub-groups in the name.")
	host = (spec.host or _default_host(spec.provider)).strip().lower()
	if not _HOST_RE.match(host) or host.startswith("-"):
		raise DiscoveryError("Invalid Git host name.")
	if spec.provider == PROVIDER_BITBUCKET and host != "bitbucket.org":
		raise DiscoveryError("Bitbucket sources are supported on bitbucket.org only.")
	try:
		_check_host_allowed(
			host.split(":")[0], allow_private_hosts=allow_private_hosts, resolve=resolve, resolver=None
		)
	except DiscoveryError:
		raise
	except RepoValidationError as exc:
		raise DiscoveryError(str(exc)) from None
	return CatalogSourceSpec(
		provider=spec.provider,
		namespace=namespace,
		host=host,
		include_forks=spec.include_forks,
		include_archived=spec.include_archived,
		include_private=spec.include_private,
		exclude=tuple(p.strip() for p in spec.exclude if p and p.strip()),
	)


def _default_host(provider: str) -> str:
	return {
		PROVIDER_GITHUB: "github.com",
		PROVIDER_GITLAB: "gitlab.com",
		PROVIDER_BITBUCKET: "bitbucket.org",
	}.get(provider, "")


def _auth_headers(provider: str, token: str | None, username: str | None) -> dict[str, str]:
	if not token:
		return {}
	if provider == PROVIDER_GITLAB:
		return {"PRIVATE-TOKEN": token}
	if provider == PROVIDER_GITEA:
		return {"Authorization": f"token {token}"}
	if provider == PROVIDER_BITBUCKET and username:
		import base64

		return {"Authorization": "Basic " + base64.b64encode(f"{username}:{token}".encode()).decode()}
	return {"Authorization": f"Bearer {token}"}


def list_repositories(
	spec: CatalogSourceSpec,
	*,
	token: str | None = None,
	username: str | None = None,
	allow_private_hosts: bool = False,
	resolve: bool = True,
	fetch: Fetch = http_get_json,
) -> list[DiscoveredRepo]:
	"""All repositories of the organisation after the source's filters."""
	spec = validate_spec(spec, allow_private_hosts=allow_private_hosts, resolve=resolve)
	token = token if spec.include_private else None
	headers = _auth_headers(spec.provider, token, username)
	lister = {
		PROVIDER_GITHUB: _list_github,
		PROVIDER_GITLAB: _list_gitlab,
		PROVIDER_GITEA: _list_gitea,
		PROVIDER_BITBUCKET: _list_bitbucket,
	}[spec.provider]
	repos = lister(spec, headers, fetch)
	return filter_repositories(repos, spec)


def filter_repositories(repos: list[DiscoveredRepo], spec: CatalogSourceSpec) -> list[DiscoveredRepo]:
	seen, out = set(), []
	for repo in repos:
		key = repo.web_url.lower()
		if key in seen:
			continue
		seen.add(key)
		if repo.archived and not spec.include_archived:
			continue
		if repo.fork and not spec.include_forks:
			continue
		if repo.private and not spec.include_private:
			continue
		if any(fnmatch.fnmatch(repo.name.lower(), p.lower()) for p in spec.exclude):
			continue
		out.append(repo)
	return sorted(out, key=lambda r: r.name.lower())


def _paged(first_url: str, headers: dict, fetch: Fetch, next_url: Callable) -> list:
	items, url, pages = [], first_url, 0
	while url:
		pages += 1
		if pages > MAX_PAGES:
			raise DiscoveryError("The organisation has too many repositories to list.")
		data, response_headers = fetch(url, headers)
		page_items = data.get("values", []) if isinstance(data, dict) else data
		if not isinstance(page_items, list):
			raise DiscoveryError("Unexpected response from the Git host.")
		items.extend(i for i in page_items if isinstance(i, dict))
		url = next_url(url, data, response_headers, page_items)
	return items


def _next_link(header: str | None, expected_host: str) -> str | None:
	for part in (header or "").split(","):
		match = re.search(r'<([^>]+)>\s*;\s*rel="next"', part)
		if match:
			url = match.group(1)
			parts = urllib.parse.urlsplit(url)
			if parts.scheme == "https" and parts.hostname == expected_host:
				return url
	return None


def _github_api(host: str) -> str:
	return "https://api.github.com" if host == "github.com" else f"https://{host}/api/v3"


def _list_github(spec, headers, fetch):
	api = _github_api(spec.host)
	api_host = urllib.parse.urlsplit(api).hostname
	ns = urllib.parse.quote(spec.namespace, safe="")

	def nxt(_url, _data, response_headers, _items):
		return _next_link(response_headers.get("link"), api_host)

	try:
		items = _paged(f"{api}/orgs/{ns}/repos?per_page=100&type=all", headers, fetch, nxt)
	except _NotFound:
		try:
			items = _paged(f"{api}/users/{ns}/repos?per_page=100&type=owner", headers, fetch, nxt)
		except _NotFound:
			raise DiscoveryError(f"No GitHub organisation or user named '{spec.namespace}'.") from None
	return [
		DiscoveredRepo(
			name=i.get("name") or "",
			web_url=f"https://{spec.host}/{i.get('full_name') or ''}",
			default_branch=i.get("default_branch"),
			private=bool(i.get("private")),
			fork=bool(i.get("fork")),
			archived=bool(i.get("archived") or i.get("disabled")),
			description=(i.get("description") or "")[:500],
		)
		for i in items
		if i.get("full_name")
	]


def _list_gitlab(spec, headers, fetch):
	ns = urllib.parse.quote(spec.namespace, safe="")
	base = (
		f"https://{spec.host}/api/v4/groups/{ns}/projects?include_subgroups=true&per_page=100&order_by=path"
	)

	def nxt(url, _data, response_headers, items):
		page = response_headers.get("x-next-page")
		if page and page.isdigit():
			return f"{base}&page={page}"
		return None

	try:
		items = _paged(base, headers, fetch, nxt)
	except _NotFound:
		raise DiscoveryError(f"No GitLab group named '{spec.namespace}'.") from None
	return [
		DiscoveredRepo(
			name=i.get("path") or "",
			web_url=f"https://{spec.host}/{i.get('path_with_namespace') or ''}",
			default_branch=i.get("default_branch"),
			private=(i.get("visibility") or "private") != "public",
			fork=bool(i.get("forked_from_project")),
			archived=bool(i.get("archived")),
			description=(i.get("description") or "")[:500],
		)
		for i in items
		if i.get("path_with_namespace")
	]


def _list_gitea(spec, headers, fetch):
	ns = urllib.parse.quote(spec.namespace, safe="")

	def make(kind):
		base = f"https://{spec.host}/api/v1/{kind}/{ns}/repos?limit=50"

		def nxt(url, _data, _headers, items):
			if len(items) < 50:
				return None
			page = int(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("page", ["1"])[0])
			return f"{base}&page={page + 1}"

		return f"{base}&page=1", nxt

	try:
		items = _paged(*_swap(make("orgs"), headers, fetch))
	except _NotFound:
		try:
			items = _paged(*_swap(make("users"), headers, fetch))
		except _NotFound:
			raise DiscoveryError(f"No organisation or user named '{spec.namespace}'.") from None
	return [
		DiscoveredRepo(
			name=i.get("name") or "",
			web_url=f"https://{spec.host}/{i.get('full_name') or ''}",
			default_branch=i.get("default_branch"),
			private=bool(i.get("private") or i.get("internal")),
			fork=bool(i.get("fork")),
			archived=bool(i.get("archived")),
			description=(i.get("description") or "")[:500],
		)
		for i in items
		if i.get("full_name")
	]


def _swap(pair, headers, fetch):
	first, nxt = pair
	return first, headers, fetch, nxt


def _list_bitbucket(spec, headers, fetch):
	ns = urllib.parse.quote(spec.namespace, safe="")

	def nxt(_url, data, _headers, _items):
		url = data.get("next") if isinstance(data, dict) else None
		if url and urllib.parse.urlsplit(url).hostname == "api.bitbucket.org" and url.startswith("https://"):
			return url
		return None

	try:
		items = _paged(f"https://api.bitbucket.org/2.0/repositories/{ns}?pagelen=100", headers, fetch, nxt)
	except _NotFound:
		raise DiscoveryError(f"No Bitbucket workspace named '{spec.namespace}'.") from None
	return [
		DiscoveredRepo(
			name=i.get("slug") or "",
			web_url=f"https://bitbucket.org/{i.get('full_name') or ''}",
			default_branch=(i.get("mainbranch") or {}).get("name"),
			private=bool(i.get("is_private")),
			fork=bool(i.get("parent")),
			description=(i.get("description") or "")[:500],
		)
		for i in items
		if i.get("full_name")
	]


# ---------------------------------------------------------------------------
# Refs and names
# ---------------------------------------------------------------------------


def choose_refs(
	refs: RemoteRefs, versions: list[str], default_version: str, default_branch: str | None = None
) -> tuple[str | None, dict[str, str]]:
	"""Pick the branch for each framework version and the default branch.

	A repository with a ``version-16`` branch uses it for Version 16, and so
	on. Versions without a matching branch get no reference (the app's default
	branch is used and the compatibility check decides). The default branch is
	the default version's branch when it exists, else the repository's own.
	"""
	version_refs = {v: v for v in versions if v in refs.branches}
	default = version_refs.get(default_version) or refs.head or default_branch
	if default and default not in refs.branches:
		default = next(iter(sorted(refs.branches)), None) if refs.branches else None
	return default, version_refs


def display_name(repo_name: str, title: str | None) -> str:
	name = (title or "").strip() or re.sub(r"[-_]+", " ", repo_name).strip()
	return name[:100] or repo_name[:100]


__all__ = [
	"PROVIDERS",
	"PROVIDER_BITBUCKET",
	"PROVIDER_GITEA",
	"PROVIDER_GITHUB",
	"PROVIDER_GITLAB",
	"REF_BRANCH",
	"CatalogSourceSpec",
	"DiscoveredRepo",
	"DiscoveryError",
	"choose_refs",
	"display_name",
	"filter_repositories",
	"list_repositories",
]
