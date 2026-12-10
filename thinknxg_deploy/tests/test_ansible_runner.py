"""Controller-side Ansible lookup and playbook portability checks (no bench needed)."""

import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "thinknxg_deploy" / "utils" / "ansible" / "src" / "AnsibleRunner.py"
PLAYBOOKS = ROOT / "thinknxg_deploy" / "utils" / "ansible" / "playbooks"
CALLBACKS = ROOT / "thinknxg_deploy" / "utils" / "ansible" / "callback_plugins"
RUNNER_API = ROOT / "utils" / "ansible_runner.py"

# A failing loop inside a block whose rescue ends in a generic "fail": the
# shape of build_custom_image.yml that hid the real error behind
# "One or more items failed".
RESCUED_LOOP_PLAYBOOK = """
- hosts: all
  gather_facts: false
  tasks:
    - name: Harmless ignored failure
      ansible.builtin.command: /bin/false
      ignore_errors: true
    - name: Build
      block:
        - name: Copy files
          ansible.builtin.copy:
            content: "x"
            dest: "{{ missing_dir }}/sub/{{ item }}"
          loop: [a, b]
      rescue:
        - name: Fail build
          ansible.builtin.fail:
            msg: "Image build failed."
    - name: Secret step
      ansible.builtin.debug:
        msg: "TOKEN-SHOULD-NOT-APPEAR"
      no_log: true
"""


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


def load_runner_api():
	"""Import utils/ansible_runner.py with its Frappe-side imports stubbed."""
	stubs = {
		name: types.ModuleType(name)
		for name in (
			"frappe",
			"thinknxg_deploy.thinknxg_deploy.doctype.ansible_log.ansible_log",
			"thinknxg_deploy.thinknxg_deploy.utils.ansible.src.AnsibleRunner",
		)
	}
	stubs["thinknxg_deploy.thinknxg_deploy.doctype.ansible_log.ansible_log"].log_ansible_result = None
	stubs["thinknxg_deploy.thinknxg_deploy.utils.ansible.src.AnsibleRunner"].AnsibleOps = None
	stubs["frappe"].whitelist = lambda *a, **k: lambda f: f
	with mock.patch.dict(sys.modules, stubs):
		spec = importlib.util.spec_from_file_location("ansible_runner_api_under_test", RUNNER_API)
		module = importlib.util.module_from_spec(spec)
		spec.loader.exec_module(module)
	return module


def find_playbook_binary():
	return load_runner().find_ansible_binary("ansible-playbook")


@unittest.skipUnless(find_playbook_binary(), "ansible-playbook not installed")
class JsonCallbackTests(unittest.TestCase):
	"""Runs a real playbook through callback_plugins/thinknxg_json.py."""

	@classmethod
	def setUpClass(cls):
		cls.tmp = tempfile.TemporaryDirectory()
		playbook = Path(cls.tmp.name) / "play.yml"
		playbook.write_text(RESCUED_LOOP_PLAYBOOK)
		env = dict(os.environ)
		env.update(
			ANSIBLE_STDOUT_CALLBACK="thinknxg_json",
			ANSIBLE_CALLBACK_PLUGINS=str(CALLBACKS),
			ANSIBLE_LOAD_CALLBACK_PLUGINS="True",
			ANSIBLE_NOCOLOR="1",
		)
		proc = subprocess.run(
			[
				find_playbook_binary(),
				"-i",
				"localhost,",
				"-c",
				"local",
				str(playbook),
				"-e",
				f"missing_dir={cls.tmp.name}/does-not-exist",
			],
			capture_output=True,
			text=True,
			env=env,
			timeout=120,
			check=False,
		)
		cls.rc = proc.returncode
		cls.stdout = proc.stdout
		cls.output = json.loads(proc.stdout)

	@classmethod
	def tearDownClass(cls):
		cls.tmp.cleanup()

	def test_document_layout(self):
		self.assertNotEqual(self.rc, 0)
		tasks = [t["task"]["name"] for t in self.output["plays"][0]["tasks"]]
		self.assertIn("Copy files", tasks)
		self.assertEqual(self.output["stats"]["localhost"]["failures"], 1)
		self.assertEqual(self.output["stats"]["localhost"]["rescued"], 1)

	def test_no_log_output_is_censored(self):
		self.assertNotIn("TOKEN-SHOULD-NOT-APPEAR", self.stdout)

	def test_failure_message_shows_cause_not_loop_summary(self):
		api = load_runner_api()
		message = api.failure_message({"data": {"raw_json": self.output}})
		self.assertTrue(message.startswith("Copy files: "), message)
		self.assertIn("does not exist", message)
		self.assertNotIn("One or more items failed", message)
		self.assertIn("Fail build: Image build failed.", message)
		self.assertNotIn("Harmless ignored failure", message)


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

	def test_copy_destinations_are_created(self):
		"""Regression: copy into context/thinknxg failed because the folder did not exist."""
		text = (PLAYBOOKS / "build_custom_image.yml").read_text()
		create = text.index('path: "{{ context_dir }}/thinknxg"')
		copy = text.index('dest: "{{ context_dir }}/thinknxg/{{ item }}"')
		self.assertLess(create, copy)

	def test_no_lookups_in_play_vars(self):
		"""A lookup in play vars is re-run by every task (backup_site.yml read the date per task)."""
		offenders = []
		for playbook in sorted(PLAYBOOKS.glob("*.yml")):
			for play in yaml.safe_load(playbook.read_text()) or []:
				for name, value in (play.get("vars") or {}).items():
					if isinstance(value, str) and ("lookup(" in value or "query(" in value):
						offenders.append(f"{playbook.name}: {name}")
		self.assertEqual(offenders, [])

	def test_failure_text_includes_command_stderr(self):
		api = load_runner_api()
		result = {
			"data": {
				"raw_json": {
					"plays": [
						{
							"tasks": [
								{
									"task": {"name": "Copy backup to host"},
									"hosts": {
										"h": {
											"failed": True,
											"rc": 1,
											"msg": "non-zero return code",
											"stderr": "Error response from daemon: Could not find the file /x",
										}
									},
								}
							]
						}
					]
				}
			}
		}
		message = api.failure_message(result)
		self.assertIn("Copy backup to host: non-zero return code", message)
		self.assertIn("Could not find the file /x", message)

	def test_pyproject_declares_ansible_core(self):
		pyproject = (ROOT.parent / "pyproject.toml").read_text()
		self.assertRegex(pyproject, r'"ansible-core>=')


if __name__ == "__main__":
	unittest.main()
