# Copyright (c) 2025, Venkatesh M and Contributors
# See license.txt

import frappe
from frappe.tests import IntegrationTestCase

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = ["App Version"]


def make_app(**values):
	doc = frappe.get_doc(
		{
			"doctype": "Apps",
			"app_name": values.pop("app_name", f"Test App {frappe.generate_hash(length=6)}"),
			"repo_url": "https://github.com/acme/acme_app",
			"branch": "version-16",
			"is_public": 1,
			"enabled": 1,
			**values,
		}
	)
	doc.flags.skip_dns_check = True  # no network access in tests
	return doc


class IntegrationTestApps(IntegrationTestCase):
	def test_normalises_web_url_and_records_owner(self):
		doc = make_app(
			repo_url="https://gitlab.example.com/acme/tools/acme_app/-/tree/release-2", branch=None
		)
		doc.insert()
		self.assertEqual(doc.repo_url, "https://gitlab.example.com/acme/tools/acme_app")
		self.assertEqual(doc.branch, "release-2")
		self.assertEqual(doc.git_host, "gitlab.example.com")
		self.assertEqual(doc.repository_owner, "acme")

	def test_rejects_insecure_and_credential_urls(self):
		for url in (
			"http://github.com/acme/acme_app",
			"git://github.com/acme/acme_app.git",
			"https://user:token@github.com/acme/acme_app",
			"file:///etc/passwd",
		):
			with self.subTest(url=url), self.assertRaises(frappe.ValidationError):
				make_app(repo_url=url).insert()

	def test_rejects_unsafe_refs(self):
		for ref in ("--upload-pack=x", "main;rm -rf /", "a..b"):
			with self.subTest(ref=ref), self.assertRaises(frappe.ValidationError):
				make_app(branch=ref).insert()

	def test_private_repository_requires_token_and_encrypts_it(self):
		with self.assertRaises(frappe.ValidationError):
			make_app(is_public=0).insert()
		doc = make_app(is_public=0, pat_token="ghp_testtoken123")
		doc.insert()
		stored = frappe.db.get_value("Apps", doc.name, "pat_token")
		self.assertNotEqual(stored, "ghp_testtoken123")
		self.assertEqual(doc.get_password("pat_token"), "ghp_testtoken123")

	def test_framework_package_is_framework_source(self):
		doc = make_app(scrubbed_name="frappe", repo_url="https://github.com/acme/frappe-fork")
		doc.insert()
		self.assertEqual(doc.is_framework, 1)
		self.assertEqual(doc.app_category, "Framework")

	def test_catalog_is_seeded(self):
		self.assertTrue(frappe.db.exists("App Version", "version-16"))
		self.assertEqual(
			frappe.db.get_value("Apps", "thinkNXG", "repo_url"), "https://github.com/thinknxg/thinkNXG"
		)
		self.assertEqual(frappe.db.get_value("Apps", "thinkNXG", "is_framework"), 1)
		self.assertEqual(frappe.db.get_value("Apps", "ERPNext", "is_framework"), 0)

	def test_ssh_source_with_deploy_key(self):
		doc = make_app(repo_url="git@github.com:acme/acme_app.git", is_public=1)
		doc.insert()
		self.assertEqual(doc.repo_url, "ssh://git@github.com/acme/acme_app")
		self.assertEqual(doc.is_public, 0)  # deploy keys make a source private
		result = doc.generate_deploy_key()
		self.assertTrue(result["public_key"].startswith("ssh-ed25519 "))
		self.assertNotIn("PRIVATE", str(result))
		doc.reload()
		stored = doc.ssh_private_key_encrypted
		self.assertTrue(stored)
		self.assertNotIn("PRIVATE KEY", stored)
		from thinknxg_deploy.thinknxg_deploy.utils import sources

		self.assertIn("OPENSSH PRIVATE KEY", sources.get_ssh_private_key(doc))
		github = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
		doc.pin_host_keys(github)
		doc.reload()
		self.assertIn("SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU", doc.ssh_host_fingerprints)
		creds = sources.get_credentials(doc)
		self.assertTrue(creds.ssh_private_key and creds.known_hosts)

	def test_ssh_host_keys_must_match_repository_host(self):
		doc = make_app(repo_url="git@github.com:acme/acme_app.git")
		doc.ssh_known_hosts = (
			"gitlab.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
		)
		with self.assertRaises(frappe.ValidationError):
			doc.insert()
