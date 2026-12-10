"""Install / migrate hooks: seed the version catalog and default app sources.

Existing records are never modified, so operator changes made from the desk
(mirrors, forks, pinned tags, disabled versions) survive every migrate.
"""

import frappe

from thinknxg_deploy.stack import catalog

_VERSION_FIELDS = (
	"version",
	"scrubbed_version",
	"major",
	"enabled",
	"is_default",
	"python_version",
	"node_version",
	"base_image_prefix",
	"base_image_tag",
	"default_docker_image",
	"mariadb_image",
	"mariadb_args",
	"mariadb_healthcheck",
	"redis_image",
	"frappe_docker_repo",
	"frappe_docker_ref",
	"badge_image",
	"description",
)


def after_install():
	sync_catalog()
	_initial_source_sync()


def after_migrate():
	sync_catalog()
	_initial_source_sync()


def _initial_source_sync():
	from thinknxg_deploy.thinknxg_deploy.utils.catalog_sync import enqueue_initial_syncs

	enqueue_initial_syncs()


def sync_catalog():
	for spec in catalog.FRAMEWORK_VERSIONS.values():
		if frappe.db.exists("App Version", spec["scrubbed_version"]):
			continue
		doc = frappe.new_doc("App Version")
		doc.update({field: spec.get(field) for field in _VERSION_FIELDS})
		if spec.get("is_default") and frappe.db.exists("App Version", {"is_default": 1}):
			doc.is_default = 0
		doc.insert(ignore_permissions=True)

	for source in catalog.DEFAULT_APP_SOURCES:
		if frappe.db.exists("Apps", source["name"]):
			continue
		default_version = catalog.DEFAULT_FRAMEWORK_VERSION
		doc = frappe.new_doc("Apps")
		doc.update(
			{
				"app_name": source["name"],
				"scrubbed_name": source["scrubbed_name"],
				"app_category": source["app_category"],
				"publisher": source["publisher"],
				"repo_url": source["repo_url"],
				"ref_type": "Branch",
				"branch": source["refs"].get(default_version) or next(iter(source["refs"].values())),
				"order": source["order"],
				"enabled": 1,
				"is_public": 1,
				"required_apps": "\n".join(source["required_apps"]),
			}
		)
		for version, ref in source["refs"].items():
			if frappe.db.exists("App Version", version):
				doc.append("version_refs", {"frappe_version": version, "ref_type": "Branch", "ref": ref})
		doc.flags.skip_dns_check = True
		doc.insert(ignore_permissions=True)

	for source in catalog.DEFAULT_CATALOG_SOURCES:
		if frappe.db.exists("App Catalog Source", source["source_name"]):
			continue
		doc = frappe.new_doc("App Catalog Source")
		doc.update(source)
		doc.flags.skip_dns_check = True  # trusted seed data; no network during install
		doc.insert(ignore_permissions=True)
