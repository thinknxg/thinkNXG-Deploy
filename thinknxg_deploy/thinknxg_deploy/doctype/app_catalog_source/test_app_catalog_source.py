# Copyright (c) 2026, thinkNXG Technologies and contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from thinknxg_deploy.stack.gitrepo import AppMetadata, RemoteRefs
from thinknxg_deploy.thinknxg_deploy.utils import catalog_sync

IGNORE_TEST_RECORD_DEPENDENCIES = ["App Version"]


class FakeClient:
	"""Two repositories: a Frappe app with a version-16 branch, and a website."""

	def ls_remote(self, repo, credentials=None):
		return RemoteRefs(branches={"main": "a" * 40, "version-16": "b" * 40}, head="main")

	def fetch_metadata(self, repo, ref, credentials=None, ref_type=None):
		if repo.name == "website":
			return AppMetadata(is_frappe_app=False)
		return AppMetadata(
			package="acme_tools", title="Acme Tools", version="1.2.0", is_frappe_app=True, commit="b" * 40
		)


def fake_fetch(url, headers):
	assert "Authorization" not in headers  # public sources send no token
	return (
		[
			{"name": "acme-tools", "full_name": "acmetest/acme-tools", "default_branch": "main"},
			{"name": "website", "full_name": "acmetest/website", "default_branch": "main"},
			{"name": "old", "full_name": "acmetest/old", "archived": True},
		],
		{},
	)


class IntegrationTestAppCatalogSource(IntegrationTestCase):
	def make_source(self):
		doc = frappe.get_doc(
			{
				"doctype": "App Catalog Source",
				"source_name": f"Acme {frappe.generate_hash(length=5)}",
				"provider": "GitHub",
				"host": "github.com",
				"namespace": "acmetest",
				"app_category": "Third Party",
			}
		)
		with patch("thinknxg_deploy.stack.discovery._check_host_allowed"):
			doc.insert()
		return doc

	def test_imports_only_frappe_apps_and_keeps_operator_changes(self):
		source = self.make_source()
		with (
			patch("thinknxg_deploy.stack.discovery._check_host_allowed"),
			patch("thinknxg_deploy.stack.gitrepo._check_host_allowed"),
		):
			result = catalog_sync.sync_source(source.name, client=FakeClient(), fetch=fake_fetch)
		self.assertTrue(result["ok"])
		self.assertEqual(result["counts"], {"Imported": 1, "Not a Frappe App": 1})
		app = frappe.get_doc("Apps", {"catalog_source": source.name})
		self.assertEqual((app.scrubbed_name, app.branch, app.is_public), ("acme_tools", "version-16", 1))

		app.db_set("branch", "main")  # an operator change survives the next sync
		with (
			patch("thinknxg_deploy.stack.discovery._check_host_allowed"),
			patch("thinknxg_deploy.stack.gitrepo._check_host_allowed"),
		):
			result = catalog_sync.sync_source(source.name, client=FakeClient(), fetch=fake_fetch)
		self.assertEqual(result["counts"], {"Updated": 1, "Not a Frappe App": 1})
		self.assertEqual(frappe.db.get_value("Apps", app.name, "branch"), "main")

	def test_thinknxg_source_is_seeded(self):
		self.assertTrue(
			frappe.db.exists("App Catalog Source", {"namespace": "thinknxg", "provider": "GitHub"})
		)
