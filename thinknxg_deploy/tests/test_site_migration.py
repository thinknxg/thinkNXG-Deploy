"""Migration of an imported site: planner, count comparison, playbook syntax."""

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

from thinknxg_deploy.stack import site_migration as sm

PLAYBOOKS = Path(__file__).resolve().parents[1] / "thinknxg_deploy" / "utils" / "ansible" / "playbooks"

CATALOG = [
	{
		"name": "Frappe",
		"scrubbed_name": "frappe",
		"repo_url": "https://github.com/thinknxg/thinkNXG",
		"branch": "version-16",
		"is_framework": 1,
	},
	{
		"name": "ERPNext",
		"scrubbed_name": "erpnext",
		"repo_url": "https://github.com/thinknxg/thinkNXG-ERP",
		"branch": "version-16",
		"is_framework": 0,
	},
]
VERSIONS = [{"name": "Version 16", "major": 16, "enabled": 1}]


def imported(**kw):
	data = {
		"site_apps_known": 1,
		"framework_version": "16.1.0",
		"apps": [
			{
				"app": "frappe",
				"version": "16.1.0",
				"branch": "version-16",
				"commit": "a" * 40,
				"repo_url": "https://github.com/thinknxg/thinkNXG.git",
				"installed_on_site": 1,
			},
			{
				"app": "erpnext",
				"version": "16.1.0",
				"branch": "version-16",
				"commit": "b" * 40,
				"repo_url": "https://github.com/thinknxg/thinkNXG-ERP",
				"installed_on_site": 1,
			},
		],
	}
	data.update(kw)
	return data


class PlanTests(unittest.TestCase):
	def test_ready(self):
		report = sm.plan(imported(), CATALOG, VERSIONS)
		self.assertTrue(report["ok"], report["errors"])
		self.assertEqual(report["version"], "Version 16")
		self.assertEqual(report["framework"]["app"], "Frappe")
		self.assertEqual([r["app"] for r in report["apps"]], ["ERPNext"])
		rows = sm.image_rows(report)
		self.assertEqual(rows[0]["resolved_commit"], "b" * 40)
		self.assertEqual(rows[0]["pin_commit"], 1)

	def test_unknown_site_apps_blocks(self):
		self.assertFalse(sm.plan(imported(site_apps_known=0), CATALOG, VERSIONS)["ok"])

	def test_app_without_repo_or_catalog_blocks(self):
		data = imported()
		data["apps"].append({"app": "custom", "commit": "c" * 40, "installed_on_site": 1, "repo_url": ""})
		data["apps"].append(
			{
				"app": "other",
				"commit": "d" * 40,
				"installed_on_site": 1,
				"repo_url": "https://example.com/x/other",
			}
		)
		report = sm.plan(data, CATALOG, VERSIONS)
		self.assertFalse(report["ok"])
		self.assertTrue(any("custom" in e for e in report["errors"]))
		self.assertTrue(any("not in the app catalog" in e for e in report["errors"]))

	def test_missing_commit_blocks(self):
		data = imported()
		data["apps"][1]["commit"] = ""
		self.assertFalse(sm.plan(data, CATALOG, VERSIONS)["ok"])

	def test_version_not_set_up(self):
		report = sm.plan(imported(framework_version="15.4.0"), CATALOG, VERSIONS)
		self.assertFalse(report["ok"])
		self.assertIn("15", report["errors"][0])

	def test_local_changes(self):
		data = imported()
		data["apps"][1]["has_local_changes"] = True
		self.assertFalse(sm.plan(data, CATALOG, VERSIONS)["ok"])
		self.assertTrue(sm.plan(data, CATALOG, VERSIONS, accept_local_changes=True)["ok"])

	def test_apps_not_on_site_are_left_out_with_a_note(self):
		data = imported()
		data["apps"].append({"app": "hrms", "installed_on_site": 0, "repo_url": ""})
		report = sm.plan(data, CATALOG, VERSIONS)
		self.assertTrue(report["ok"])
		self.assertTrue(any("hrms" in w for w in report["warnings"]))

	def test_detached_head_warns(self):
		data = imported()
		data["apps"][1]["branch"] = ""
		report = sm.plan(data, CATALOG, VERSIONS)
		self.assertTrue(report["ok"])
		self.assertEqual(report["apps"][0]["ref"], "version-16")
		self.assertTrue(report["warnings"])


class HelperTests(unittest.TestCase):
	def test_bench_name(self):
		self.assertEqual(sm.suggest_bench_name("ERP.Example.com"), "erp-example-com")
		self.assertEqual(sm.suggest_bench_name("erp.example.com", {"erp-example-com"}), "erp-example-com-2")
		self.assertTrue(sm.BENCH_NAME_RE.match(sm.suggest_bench_name("")))

	def test_domain(self):
		self.assertTrue(sm.is_domain("erp.example.com"))
		self.assertFalse(sm.is_domain("erp example.com"))
		self.assertFalse(sm.is_domain("a;b"))

	def test_counts(self):
		counts = sm.parse_counts("noise\nCOUNT User 7\nCOUNT File 120\n")
		self.assertEqual(counts, {"User": 7, "File": 120})
		self.assertEqual(sm.compare_counts(counts, dict(counts)), [])
		self.assertEqual(len(sm.compare_counts(counts, {"User": 7, "File": 3})), 1)
		self.assertEqual(len(sm.compare_counts(counts, {})), 2)


class PlaybookTests(unittest.TestCase):
	def test_yaml_and_gates(self):
		for name in ("migrate_old_site.yml", "migrate_new_site.yml", "compose_up.yml"):
			yaml.safe_load((PLAYBOOKS / name).read_text())

	@unittest.skipUnless(shutil.which("ansible-playbook"), "ansible not installed")
	def test_syntax(self):
		for name in ("migrate_old_site.yml", "migrate_new_site.yml"):
			out = subprocess.run(
				["ansible-playbook", "--syntax-check", "-i", "localhost,", str(PLAYBOOKS / name)],
				capture_output=True,
				text=True,
			)
			self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

	def test_no_secret_in_logged_tasks(self):
		text = (PLAYBOOKS / "migrate_new_site.yml").read_text()
		for marker in ("Restore database and files", "Carry over the encryption key"):
			block = text.split(marker, 1)[1].split("- name:", 1)[0]
			self.assertIn("no_log: true", block, marker)
