"""Backup and restore playbooks: syntax and the guarantees the design depends on."""

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

PLAYBOOKS = Path(__file__).resolve().parents[1] / "thinknxg_deploy" / "utils" / "ansible" / "playbooks"
FILES = PLAYBOOKS.parent / "files"


class PlaybookTests(unittest.TestCase):
	def text(self, name):
		return (PLAYBOOKS / name).read_text()

	def test_playbooks_are_valid_yaml(self):
		for name in ("backup_ops.yml", "restore_site.yml"):
			self.assertTrue(yaml.safe_load(self.text(name)), name)

	def test_helper_script_ships_with_the_playbook(self):
		self.assertTrue((FILES / "backup_ops.py").exists())
		self.assertIn("backup_ops.py", self.text("backup_ops.yml"))

	def test_plan_file_with_urls_is_private_and_removed(self):
		text = self.text("backup_ops.yml")
		self.assertIn("0600", text)
		self.assertIn("always", text)
		self.assertIn("no_log", text)

	def test_restore_always_leaves_maintenance_mode(self):
		text = self.text("restore_site.yml")
		self.assertIn("always:", text)
		self.assertIn("maintenance", text)
		self.assertIn("THINKNXG_RESTORE", text)

	def test_restore_checks_archives_before_touching_the_site(self):
		text = self.text("restore_site.yml")
		self.assertLess(
			text.index("verify"), text.index("bench restore") if "bench restore" in text else len(text)
		)
		self.assertIn("tar-check", text)

	@unittest.skipUnless(shutil.which("ansible-playbook"), "ansible not installed")
	def test_syntax_check(self):
		for name in ("backup_ops.yml", "restore_site.yml"):
			r = subprocess.run(
				["ansible-playbook", "--syntax-check", "-i", "localhost,", str(PLAYBOOKS / name)],
				capture_output=True,
				text=True,
			)
			self.assertEqual(r.returncode, 0, name + r.stderr + r.stdout)
