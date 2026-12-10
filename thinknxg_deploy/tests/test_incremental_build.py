"""Incremental (fast) upgrade build: in-image script, playbook gate, reasons."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from thinknxg_deploy.stack import incremental

ANSIBLE_DIR = Path(__file__).resolve().parents[1] / "thinknxg_deploy" / "utils" / "ansible"
SCRIPT = ANSIBLE_DIR / "files" / "incremental_update.py"
PLAYBOOK = ANSIBLE_DIR / "playbooks" / "build_custom_image.yml"


def _git(cwd, *args):
	return subprocess.run(
		["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
		check=True,
		capture_output=True,
		text=True,
	).stdout.strip()


def _executable(path, body):
	path.write_text(body)
	path.chmod(path.stat().st_mode | stat.S_IEXEC)


class IncrementalScriptTests(unittest.TestCase):
	"""Runs incremental_update.py against a bench laid out like a built image."""

	def setUp(self):
		self.tmp = Path(tempfile.mkdtemp(prefix="thinknxg-incremental-"))
		self.addCleanup(shutil.rmtree, self.tmp)
		self.bench = self.tmp / "bench"
		(self.bench / "apps").mkdir(parents=True)
		(self.bench / "sites").mkdir()
		(self.bench / "assets").mkdir()  # the image keeps compiled assets here
		(self.bench / "assets" / "assets.json").write_text("{}")
		self.site_packages = self.bench / "env" / "lib" / "python3.14" / "site-packages"
		self.site_packages.mkdir(parents=True)
		(self.bench / "env" / "bin").mkdir()
		self.python_ok = self.bench / "env" / "bin" / "python"
		_executable(self.python_ok, "#!/bin/sh\nexit 0\n")
		self.bin = self.tmp / "bin"
		self.bin.mkdir()
		self.bench_log = self.tmp / "bench.log"
		self.add_dist_info = ""
		self.manifest = []
		self.apps_txt = ["frappe"]

	def fake_bench(self):
		extra = (
			f'mkdir -p "{self.site_packages}/{self.add_dist_info}" && '
			f'touch "{self.site_packages}/{self.add_dist_info}/METADATA" && '
			f'rm -rf "{self.site_packages}/old.pth" "{self.site_packages}/acme_app-1.0.0.dist-info"\n'
			if self.add_dist_info
			else ""
		)
		_executable(
			self.bin / "bench",
			f'#!/bin/sh\necho "$@" >> "{self.bench_log}"\nif [ "$1" = "setup" ]; then {extra}: ; fi\n',
		)

	def upstream(self, package, versions, extra_files=None):
		repo = self.tmp / "upstream" / package
		(repo / package).mkdir(parents=True)
		_git(repo, "init", "-q", "-b", "main")
		_git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")
		(repo / package / "hooks.py").write_text(f'app_name = "{package}"\n')
		commits = []
		for idx, version in enumerate(versions):
			(repo / package / "__init__.py").write_text(f'__version__ = "{version}"\n')
			for name, content in (extra_files or {}).get(idx, {}).items():
				target = repo / package / name
				if content is None:
					target.unlink()
				else:
					target.write_text(content)
			_git(repo, "add", "-A")
			_git(repo, "commit", "-q", "-m", version)
			commits.append(_git(repo, "rev-parse", "HEAD"))
		return f"file://{repo}", commits

	def installed(self, package, url, version, files=None):
		"""An app as the image has it: no .git, recorded in the manifest."""
		app = self.bench / "apps" / package / package
		app.mkdir(parents=True)
		(app / "__init__.py").write_text(f'__version__ = "{version}"\n')
		(app / "hooks.py").write_text(f'app_name = "{package}"\n')
		for name, content in (files or {}).items():
			(app / name).write_text(content)
		self.manifest.append(
			{"app": package, "repo_url": url, "branch": "main", "commit": "0" * 40, "version": version}
		)
		self.apps_txt.append(package)

	def run_script(self, entries, changed, expect_rc=0):
		(self.bench / "thinknxg-build.json").write_text(json.dumps({"apps": self.manifest}))
		(self.bench / "sites" / "apps.txt").write_text("\n".join(self.apps_txt) + "\n")
		self.fake_bench()
		apps_json = self.tmp / "apps.json"
		apps_json.write_text(json.dumps(entries))
		env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "GIT_ALLOW_PROTOCOL": "file"}
		proc = subprocess.run(
			[sys.executable, str(SCRIPT), str(apps_json), str(self.bench), changed],
			capture_output=True,
			text=True,
			env=env,
		)
		self.assertEqual(proc.returncode, expect_rc, proc.stdout + proc.stderr)
		return proc

	def bench_calls(self):
		return self.bench_log.read_text().splitlines() if self.bench_log.exists() else []

	def test_replaces_only_the_upgraded_app(self):
		url, commits = self.upstream(
			"acme_app", ["1.0.0", "2.0.0"], {0: {"old.py": "x = 1\n"}, 1: {"old.py": None}}
		)
		self.installed("acme_app", url, "1.0.0", files={"old.py": "x = 1\n"})
		self.installed("other_app", "https://github.com/acme/other_app", "3.0.0")
		self.run_script([{"url": url, "branch": "main"}], "acme_app")

		app = self.bench / "apps" / "acme_app" / "acme_app"
		self.assertIn("2.0.0", (app / "__init__.py").read_text())
		self.assertFalse((app / "old.py").exists(), "files deleted upstream must not survive")
		self.assertTrue((self.bench / "apps" / "other_app" / "other_app" / "__init__.py").exists())
		self.assertEqual(self.bench_calls(), ["setup requirements acme_app", "build --apps acme_app"])

		manifest = {a["app"]: a for a in json.loads((self.bench / "thinknxg-build.json").read_text())["apps"]}
		self.assertEqual(manifest["acme_app"]["commit"], commits[-1])
		self.assertEqual(manifest["acme_app"]["version"], "2.0.0")
		self.assertEqual(manifest["other_app"]["version"], "3.0.0")

		delta = json.loads((self.bench / "thinknxg-delta.json").read_text())
		self.assertEqual(
			delta, {"apps": ["acme_app"], "env_changed": False, "env": {"changed": 0, "removed": 0}}
		)
		# bench build writes to sites/assets; the old assets were moved there first.
		self.assertTrue((self.bench / "sites" / "assets" / "assets.json").exists())

	def test_pins_commit_and_ignores_unchanged_apps(self):
		url, commits = self.upstream("acme_app", ["1.0.0", "2.0.0", "3.0.0"])
		self.installed("acme_app", url, "1.0.0")
		self.run_script([{"url": url, "branch": "main", "commit": commits[1]}], "acme_app")
		manifest = json.loads((self.bench / "thinknxg-build.json").read_text())["apps"]
		self.assertEqual(manifest[0]["commit"], commits[1])
		self.assertTrue(manifest[0]["pinned"])

	def test_adds_new_app_and_registers_it(self):
		url_a, _ = self.upstream("acme_app", ["1.0.0"])
		url_b, _ = self.upstream("new_app", ["0.1.0"])
		self.installed("acme_app", url_a, "1.0.0")
		self.run_script([{"url": url_a, "branch": "main"}, {"url": url_b, "branch": "main"}], "")
		self.assertTrue((self.bench / "apps" / "new_app" / "new_app" / "hooks.py").exists())
		self.assertEqual(
			(self.bench / "sites" / "apps.txt").read_text().split(), ["frappe", "acme_app", "new_app"]
		)
		self.assertEqual(self.bench_calls(), ["setup requirements new_app", "build --apps new_app"])

	def test_detects_python_environment_change(self):
		url, _ = self.upstream("acme_app", ["1.0.0", "2.0.0"])
		self.installed("acme_app", url, "1.0.0")
		(self.site_packages / "old.pth").write_text("/old\n")
		old_info = self.site_packages / "acme_app-1.0.0.dist-info"
		old_info.mkdir()
		(old_info / "METADATA").write_text("Version: 1.0.0\n")
		(self.site_packages / "kept.py").write_text("x = 1\n")
		self.add_dist_info = "humanize-4.9.0.dist-info"
		self.run_script([{"url": url, "branch": "main"}], "acme_app")
		delta = json.loads((self.bench / "thinknxg-delta.json").read_text())
		self.assertTrue(delta["env_changed"])
		# new folder + its file; the old folder is removed as a whole
		self.assertEqual(delta["env"], {"changed": 2, "removed": 2})
		staged = self.bench / ".thinknxg-env-delta" / "env" / "lib" / "python3.14" / "site-packages"
		self.assertTrue((staged / "humanize-4.9.0.dist-info" / "METADATA").exists())
		self.assertFalse((staged / "kept.py").exists(), "unchanged files are not staged")
		removed = (self.bench / "thinknxg-env-removed.txt").read_text().split()
		self.assertEqual(
			removed,
			[
				"env/lib/python3.14/site-packages/acme_app-1.0.0.dist-info",
				"env/lib/python3.14/site-packages/old.pth",
			],
		)

	def assert_falls_back(self, proc, words):
		self.assertIn(incremental.MARKER, proc.stdout)
		self.assertIn(words, proc.stdout)
		self.assertEqual(self.bench_calls(), [], "nothing may be built when falling back")

	def test_falls_back_for_framework_upgrade(self):
		self.installed("frappe", "https://github.com/thinknxg/thinkNXG", "16.0.0")
		proc = self.run_script([], "frappe", expect_rc=3)
		self.assert_falls_back(proc, "framework")

	def test_falls_back_when_python_environment_is_unusable(self):
		url, _ = self.upstream("acme_app", ["1.0.0"])
		self.installed("acme_app", url, "1.0.0")
		_executable(self.python_ok, "#!/bin/sh\nexit 1\n")
		proc = self.run_script([{"url": url, "branch": "main"}], "acme_app", expect_rc=3)
		self.assert_falls_back(proc, "Python environment")

	def test_falls_back_without_manifest(self):
		self.fake_bench()
		apps_json = self.tmp / "apps.json"
		apps_json.write_text("[]")
		proc = subprocess.run(
			[sys.executable, str(SCRIPT), str(apps_json), str(self.bench), "acme_app"],
			capture_output=True,
			text=True,
		)
		self.assertEqual(proc.returncode, 3)
		self.assertIn("no build manifest", proc.stdout)

	def test_falls_back_when_source_no_longer_has_the_app(self):
		url, _ = self.upstream("renamed_app", ["1.0.0"])
		self.installed("acme_app", url, "1.0.0")
		proc = self.run_script([{"url": url, "branch": "main"}], "acme_app", expect_rc=3)
		self.assertIn("does not contain that app", proc.stdout)


class IncrementalReasonTests(unittest.TestCase):
	def test_reason_from_playbook_gate(self):
		msg = (
			"Decide whether the incremental build can be used: THINKNXG_INCREMENTAL_UNSUPPORTED "
			"the current image erp:1 is not on this server"
		)
		self.assertEqual(incremental.failure_reason(msg), "the current image erp:1 is not on this server")

	def test_reason_from_build_log(self):
		msg = (
			"Fail build: THINKNXG_INCREMENTAL_UNSUPPORTED Image build failed. Last log lines: #12 0.4 + x | "
			"#12 1.2 THINKNXG_INCREMENTAL_UNSUPPORTED framework upgrades need a full build | #12 ERROR"
		)
		self.assertEqual(incremental.failure_reason(msg), "framework upgrades need a full build")

	def test_generic_reason(self):
		msg = "Fail build: THINKNXG_INCREMENTAL_UNSUPPORTED Image build failed. Last log lines: oom"
		self.assertEqual(incremental.failure_reason(msg), incremental.DEFAULT_REASON)


@unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook not installed")
class IncrementalPlaybookGateTests(unittest.TestCase):
	"""The playbook refuses the incremental path before touching anything when
	the current image is missing or has too many incremental layers."""

	def run_playbook(self, inspect_output, inspect_rc):
		tmp = Path(tempfile.mkdtemp(prefix="thinknxg-gate-"))
		self.addCleanup(shutil.rmtree, tmp)
		bin_dir = tmp / "bin"
		bin_dir.mkdir()
		calls = tmp / "docker.log"
		_executable(
			bin_dir / "docker",
			f'#!/bin/sh\necho "$@" >> "{calls}"\n'
			f'case "$1 $2" in "image inspect") echo "{inspect_output}"; exit {inspect_rc};; esac\n'
			"echo 27.0.0\n",
		)
		extra = {
			"image_name": "erp:2",
			"frappe_branch": "version-16",
			"base_image_prefix": "frappe",
			"base_image_tag": "version-16",
			"frappe_docker_ref": "main",
			"frappe_path": "https://github.com/thinknxg/thinkNXG",
			"apps_json": "[]",
			"previous_image": "erp:1",
			"changed_apps": "acme_app",
			"build_root": str(tmp / "builds"),
			"ansible_become": False,
		}
		proc = subprocess.run(
			["ansible-playbook", "-i", "localhost,", "-c", "local", str(PLAYBOOK), "-e", json.dumps(extra)],
			capture_output=True,
			text=True,
			env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "ANSIBLE_NOCOLOR": "1"},
		)
		return proc, calls.read_text() if calls.exists() else ""

	def test_missing_previous_image(self):
		proc, calls = self.run_playbook("", 1)
		self.assertNotEqual(proc.returncode, 0)
		self.assertIn(incremental.MARKER, proc.stdout)
		self.assertIn("is not on this server", proc.stdout)
		self.assertNotIn("buildx build", calls)

	def test_too_many_incremental_layers(self):
		proc, calls = self.run_playbook("5", 0)
		self.assertNotEqual(proc.returncode, 0)
		self.assertIn("already has 5 incremental layers", proc.stdout)
		self.assertNotIn("buildx build", calls)


if __name__ == "__main__":
	unittest.main()
