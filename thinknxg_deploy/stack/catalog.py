"""Central registry of supported framework versions and default app sources.

This is the single place where repository URLs, branches and runtime versions
are declared. On install / migrate the entries are seeded into the editable
``App Version`` and ``Apps`` doctypes (existing records are never overwritten),
so operators can add forks, mirrors or new versions from the desk without code
changes.

Repository *ownership* is deliberately not used anywhere to decide whether an
application is valid: the catalog only provides sensible defaults.
"""

from __future__ import annotations

from copy import deepcopy

DEFAULT_FRAMEWORK_VERSION = "version-16"

# Reference: frappe_docker docker-bake.hcl / compose overrides for each major.
FRAMEWORK_VERSIONS: dict[str, dict] = {
	"version-16": {
		"version": "thinkNXG Version 16",
		"scrubbed_version": "version-16",
		"major": 16,
		"enabled": 1,
		"is_default": 1,
		"python_version": "3.14",
		"node_version": "24",
		"base_image_prefix": "frappe",
		"base_image_tag": "version-16",
		"default_docker_image": "frappe/erpnext:v16.63.0",
		"mariadb_image": "mariadb:11.8",
		"mariadb_args": "--innodb-snapshot-isolation=OFF",
		"mariadb_healthcheck": "healthcheck.sh --connect --innodb_initialized",
		"redis_image": "redis:8.6-alpine",
		"frappe_docker_repo": "https://github.com/frappe/frappe_docker",
		# frappe_docker `main` serves v16 (see its repository versioning policy).
		"frappe_docker_ref": "main",
		"badge_image": "/assets/thinknxg_deploy/images/thinknxg-version-16.svg",
		"description": "thinkNXG Framework v16 stack (Python 3.14, Node 24, MariaDB 11.8).",
	},
	"version-15": {
		"version": "thinkNXG Version 15",
		"scrubbed_version": "version-15",
		"major": 15,
		"enabled": 1,
		"is_default": 0,
		"python_version": "3.11",
		"node_version": "20",
		"base_image_prefix": "frappe",
		"base_image_tag": "version-15",
		"default_docker_image": "frappe/erpnext:v15.76.0",
		"mariadb_image": "mariadb:10.6",
		"mariadb_args": "--skip-innodb-read-only-compressed",
		"mariadb_healthcheck": "mysqladmin ping -h localhost --password=$$MYSQL_ROOT_PASSWORD",
		"redis_image": "redis:6.2-alpine",
		"frappe_docker_repo": "https://github.com/frappe/frappe_docker",
		"frappe_docker_ref": "version-15",
		"badge_image": "/assets/thinknxg_deploy/images/thinknxg-version-15.svg",
		"description": "thinkNXG Framework v15 stack (legacy, kept for existing deployments).",
	},
}

# Application categories shown in the UI. They describe *who maintains* an app
# for display purposes only; they never gate installation.
CATEGORY_FRAMEWORK = "Framework"
CATEGORY_FRAPPE = "Upstream"
CATEGORY_THINKNXG = "thinkNXG"
CATEGORY_THIRD_PARTY = "Third Party"
CATEGORY_CUSTOM = "Custom"
APP_CATEGORIES = (
	CATEGORY_FRAMEWORK,
	CATEGORY_FRAPPE,
	CATEGORY_THINKNXG,
	CATEGORY_THIRD_PARTY,
	CATEGORY_CUSTOM,
)

# Default application sources. ``refs`` maps a framework version to the Git
# reference that should be used for it. ``name`` is the Apps document name.
DEFAULT_APP_SOURCES: list[dict] = [
	{
		"name": "Frappe",
		"scrubbed_name": "frappe",
		"app_category": CATEGORY_FRAMEWORK,
		"publisher": "Frappe Technologies",
		"repo_url": "https://github.com/frappe/frappe",
		"refs": {"version-16": "version-16", "version-15": "version-15"},
		"required_apps": [],
		"order": 0,
		"is_default_framework": 0,
	},
	{
		"name": "thinkNXG",
		"scrubbed_name": "frappe",
		"app_category": CATEGORY_FRAMEWORK,
		"publisher": "thinkNXG Technologies",
		"repo_url": "https://github.com/thinknxg/thinkNXG",
		"refs": {"version-16": "version-16"},
		"required_apps": [],
		"order": 0,
		"is_default_framework": 1,
	},
	{
		"name": "ERPNext",
		"scrubbed_name": "erpnext",
		"app_category": CATEGORY_FRAPPE,
		"publisher": "Frappe Technologies",
		"repo_url": "https://github.com/frappe/erpnext",
		"refs": {"version-16": "version-16", "version-15": "version-15"},
		"required_apps": [],
		"order": 10,
		"is_default_framework": 0,
	},
]


# Git organisations whose Frappe apps are imported into the catalog
# automatically (``App Catalog Source``). Every repository is checked; only
# real Frappe apps are added. Operators can add more sources, disable this one
# or exclude repositories from the desk.
DEFAULT_CATALOG_SOURCES: list[dict] = [
	{
		"source_name": "thinkNXG",
		"provider": "GitHub",
		"host": "github.com",
		"namespace": "thinknxg",
		"app_category": CATEGORY_THINKNXG,
		"publisher": "thinkNXG Technologies",
		"enabled": 1,
		"auto_sync": 1,
		"include_forks": 1,
		"include_archived": 0,
		"include_private": 0,
	},
]


def get_framework_versions(enabled_only: bool = True) -> list[dict]:
	versions = [deepcopy(v) for v in FRAMEWORK_VERSIONS.values()]
	if enabled_only:
		versions = [v for v in versions if v.get("enabled")]
	return sorted(versions, key=lambda v: v["major"], reverse=True)


def get_framework_version(scrubbed_version: str) -> dict | None:
	version = FRAMEWORK_VERSIONS.get(scrubbed_version)
	return deepcopy(version) if version else None


def major_from_version_name(scrubbed_version: str) -> int | None:
	"""``version-16`` -> 16. Returns None for anything that is not ``version-<int>``."""
	prefix = "version-"
	if scrubbed_version and scrubbed_version.startswith(prefix):
		tail = scrubbed_version[len(prefix) :]
		if tail.isdigit():
			return int(tail)
	return None


def get_default_sources(framework_version: str | None = None) -> list[dict]:
	"""Default app sources, optionally restricted to the ones that ship a ref for a version."""
	sources = [deepcopy(s) for s in DEFAULT_APP_SOURCES]
	if framework_version:
		sources = [s for s in sources if framework_version in s["refs"]]
	return sources
