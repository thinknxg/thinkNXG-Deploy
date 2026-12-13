"""Standalone migrate playbook: syntax, safety guarantees and the API surface."""

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

PLAYBOOK = (
	Path(__file__).resolve().parents[1]
	/ "thinknxg_deploy"
	/ "utils"
	/ "ansible"
	/ "playbooks"
	/ "migrate_site.yml"
)


class MigratePlaybookTests(unittest.TestCase):
	def setUp(self):
		self.text = PLAYBOOK.read_text()
		self.play = yaml.safe_load(self.text)[0]

	def test_valid_yaml_with_block_rescue_always(self):
		block = next(t for t in self.play["tasks"] if "block" in t)
		self.assertIn("rescue", block)
		self.assertIn("always", block)

	def test_maintenance_is_always_switched_off(self):
		block = next(t for t in self.play["tasks"] if "block" in t)
		off = block["always"][0]
		self.assertIn("set-maintenance-mode off", off["ansible.builtin.command"])
		self.assertFalse(off["failed_when"])

	def test_database_and_redis_are_not_restarted(self):
		line = next(line for line in self.text.splitlines() if " restart backend" in line)
		self.assertNotRegex(line, r"\b(db|redis-cache|redis-queue)\b")

	def test_inputs_are_validated(self):
		self.assertIn("bench_name is match", self.text)
		self.assertIn("site_url is match", self.text)

	@unittest.skipUnless(shutil.which("ansible-playbook"), "ansible not installed")
	def test_syntax_check(self):
		r = subprocess.run(
			["ansible-playbook", "--syntax-check", "-i", "localhost,", str(PLAYBOOK)],
			capture_output=True,
			text=True,
		)
		self.assertEqual(r.returncode, 0, r.stderr + r.stdout)


PKG = Path(__file__).resolve().parents[1]


class MigrateApiTests(unittest.TestCase):
	def test_api_functions_exist(self):
		src = (PKG / "api.py").read_text()
		for name in ("def migrate_site(", "def get_migrate_status(", "def restart_site("):
			self.assertIn(name, src)

	def test_site_requires_deployed_and_write_permission(self):
		src = (PKG / "thinknxg_deploy" / "doctype" / "thinknxg_site" / "thinknxg_site.py").read_text()
		body = src[src.index("def migrate_now") : src.index("def run_migrate")]
		self.assertIn('check_permission("write")', body)
		self.assertIn('"Deployed"', body)
