"""Controller-side Ansible lookup and playbook portability checks (no bench needed)."""

import importlib.util
import os
import re
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "thinknxg_deploy" / "utils" / "ansible" / "src" / "AnsibleRunner.py"
PLAYBOOKS = ROOT / "thinknxg_deploy" / "utils" / "ansible" / "playbooks"


def load_runner():
	stub = sys.modules.get("frappe") or types.ModuleType("frappe")
	with mock.patch.dict(sys.modules, {"frappe": stub}):
		spec = importlib.util.spec_from_file_location("ansible_runner_under_test", RUNNER)
		module = importlib.util.module_from_spec(spec)
		sys.modules[spec.name] = module  # dataclasses look the module up here
		spec.loader.exec_module(module)
	return module


def make_executable(directory: Path, name: str) -> Path:
	path = directory / name
	path.write_text("#!/bin/sh\n")
	path.chmod(path.stat().st_mode | stat.S_IXUSR)
	return path


class FindAnsibleBinaryTests(unittest.TestCase):
	def setUp(self):
		self.runner = load_runner()
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.venv_bin = Path(self.tmp.name) / "env" / "bin"
		self.venv_bin.mkdir(parents=True)
		self.system_bin = Path(self.tmp.name) / "usr" / "bin"
		self.system_bin.mkdir(parents=True)

	def patched(self):
		python = self.venv_bin / "python"
		return (
			mock.patch.object(self.runner.sys, "executable", str(python)),
			mock.patch.object(self.runner.sys, "prefix", str(self.venv_bin.parent)),
			mock.patch.dict(os.environ, {"PATH": str(self.system_bin)}),
		)

	def find(self, name):
		a, b, c = self.patched()
		with a, b, c:
			return self.runner.find_ansible_binary(name)

	def test_finds_bench_virtualenv_copy_when_not_on_path(self):
		expected = make_executable(self.venv_bin, "ansible-playbook")
		self.assertEqual(self.find("ansible-playbook"), str(expected))

	def test_virtualenv_copy_wins_over_system_copy(self):
		expected = make_executable(self.venv_bin, "ansible-playbook")
		make_executable(self.system_bin, "ansible-playbook")
		self.assertEqual(self.find("ansible-playbook"), str(expected))

	def test_falls_back_to_path(self):
		expected = make_executable(self.system_bin, "ansible")
		self.assertEqual(self.find("ansible"), str(expected))

	def test_missing_gives_actionable_error(self):
		a, b, c = self.patched()
		with a, b, c, self.assertRaises(FileNotFoundError) as ctx:
			self.runner.AnsibleOps()
		message = str(ctx.exception)
		self.assertIn("ansible-playbook", message)
		self.assertIn("bench setup requirements", message)


class PlaybookPortabilityTests(unittest.TestCase):
	def test_playbooks_only_use_builtin_modules(self):
		"""ansible-core ships only ansible.builtin; any collection would break installs."""
		module_line = re.compile(r"^\s+-?\s*((?:[a-z0-9_]+\.){2}[a-z0-9_]+):\s*$")
		offenders = []
		for playbook in sorted(PLAYBOOKS.glob("*.yml")):
			for number, line in enumerate(playbook.read_text().splitlines(), 1):
				match = module_line.match(line)
				if match and not match.group(1).startswith("ansible.builtin."):
					offenders.append(f"{playbook.name}:{number} {match.group(1)}")
		self.assertEqual(offenders, [])

	def test_pyproject_declares_ansible_core(self):
		pyproject = (ROOT.parent / "pyproject.toml").read_text()
		self.assertRegex(pyproject, r'"ansible-core>=')


if __name__ == "__main__":
	unittest.main()
