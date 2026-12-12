"""Import of existing sites: discovery script on a server, and scan parsing."""

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from thinknxg_deploy.stack import site_import

FILES = Path(__file__).resolve().parents[1] / "thinknxg_deploy" / "utils" / "ansible" / "files"
SCRIPT = FILES / "discover_benches.py"


def load_script():
	spec = importlib.util.spec_from_file_location("discover_benches", SCRIPT)
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


def _executable(path, body):
	path.write_text(body)
	path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _git(cwd, *args):
	subprocess.run(
		["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
		check=True,
		capture_output=True,
	)


def make_bench(root, apps, sites, site_answer=None, with_git=None, manifest=None):
	"""A bench laid out like `bench init`: apps/<app>/<app>/__init__.py, sites/apps.txt.

	site_answer: what `env/bin/python -m frappe.utils.bench_helper ... list-apps`
	prints (None: the command fails, as when the database is down).
	"""
	bench = Path(root)
	for app, version in apps.items():
		pkg = bench / "apps" / app / app
		pkg.mkdir(parents=True)
		(pkg / "__init__.py").write_text(f'__version__ = "{version}"\n')
	(bench / "sites").mkdir(parents=True, exist_ok=True)
	(bench / "sites" / "apps.txt").write_text("\n".join(apps) + "\n")
	(bench / "sites" / "assets").mkdir()
	(bench / "sites" / "common_site_config.json").write_text("{}")
	for site in sites:
		(bench / "sites" / site).mkdir()
		(bench / "sites" / site / "site_config.json").write_text('{"db_password": "s3cret-db"}')
	(bench / "env" / "bin").mkdir(parents=True)
	if site_answer is None:
		_executable(bench / "env" / "bin" / "python", "#!/bin/sh\nexit 1\n")
	else:
		_executable(
			bench / "env" / "bin" / "python",
			"#!/bin/sh\n# args: -m frappe.utils.bench_helper frappe --site SITE list-apps --format json\n"
			# Frappe prints the answer as indented JSON, after other output.
			f"echo 'Loading...'\ncat <<'JSON'\n{json.dumps(site_answer, indent=1)}\nJSON\n",
		)
	for app, url in (with_git or {}).items():
		app_dir = bench / "apps" / app
		_git(app_dir, "init", "-q", "-b", "version-16")
		_git(app_dir, "add", "-A")
		_git(app_dir, "commit", "-q", "-m", "x")
		_git(app_dir, "remote", "add", "upstream", url)
	if manifest:
		(bench / "thinknxg-build.json").write_text(json.dumps({"apps": manifest}))
	return bench


class DiscoveryScriptTests(unittest.TestCase):
	def setUp(self):
		self.tmp = Path(tempfile.mkdtemp(prefix="thinknxg-discover-"))
		self.addCleanup(shutil.rmtree, self.tmp)
		self.mod = load_script()

	def test_clean_url_removes_credentials(self):
		self.assertEqual(
			self.mod.clean_url("https://user:ghp_token@github.com/acme/app.git"),
			"https://github.com/acme/app",
		)
		self.assertEqual(self.mod.clean_url("git@github.com:acme/app.git"), "git@github.com:acme/app")

	def test_finds_host_benches_and_reads_them(self):
		home = self.tmp / "home"
		make_bench(
			home / "erp" / "frappe-bench",
			{"frappe": "16.2.0", "erpnext": "16.1.0", "aluwork": "1.0.0"},
			["erp.example.com", "test.example.com"],
			site_answer={"erp.example.com": ["frappe", "erpnext", "aluwork"]},
			with_git={"erpnext": "https://bob:ghp_secret@github.com/thinknxg/thinkNXG-ERP.git"},
		)
		make_bench(home / "deep" / "a" / "b" / "c" / "d" / "bench", {"frappe": "15.0.0"}, [])
		(home / "erp" / "frappe-bench" / "apps" / "node_modules").mkdir()

		result = self.mod.discover_host(roots=(str(home), str(self.tmp / "missing")))
		self.assertEqual([b["bench_path"] for b in result], [str(home / "erp" / "frappe-bench")])
		bench = result[0]
		self.assertEqual(bench["deployment"], "Bench")
		self.assertEqual(bench["framework_version"], "16.2.0")
		apps = {a["app"]: a for a in bench["apps"]}
		self.assertEqual(apps["erpnext"]["repo_url"], "https://github.com/thinknxg/thinkNXG-ERP")
		self.assertEqual(apps["erpnext"]["branch"], "version-16")
		self.assertEqual(len(apps["erpnext"]["commit"]), 40)
		self.assertEqual(apps["aluwork"]["version"], "1.0.0")
		sites = {s["site"]: s["apps"] for s in bench["sites"]}
		# The fake python answers for erp only, so test.example.com reads as unknown.
		self.assertEqual(sites["erp.example.com"], ["frappe", "erpnext", "aluwork"])
		self.assertIsNone(sites["test.example.com"])
		dumped = json.dumps(result)
		self.assertNotIn("ghp_secret", dumped)
		self.assertNotIn("s3cret-db", dumped)

	def test_site_apps_unknown_when_database_is_down(self):
		bench = make_bench(self.tmp / "b", {"frappe": "16.0.0"}, ["one.local"], site_answer=None)
		info = self.mod.read_bench(str(bench))
		self.assertEqual(info["sites"], [{"site": "one.local", "apps": None}])

	def test_manifest_fills_missing_git_details(self):
		bench = make_bench(
			self.tmp / "b",
			{"frappe": "16.0.0", "acme": ""},
			[],
			manifest=[
				{
					"app": "acme",
					"repo_url": "https://x:tok@git.example.com/acme",
					"branch": "main",
					"commit": "a" * 40,
					"version": "2.0.0",
				}
			],
		)
		(bench / "apps" / "acme" / "acme" / "__init__.py").write_text("")
		apps = {a["app"]: a for a in self.mod.read_bench(str(bench))["apps"]}
		self.assertEqual(apps["acme"]["repo_url"], "https://git.example.com/acme")
		self.assertEqual(apps["acme"]["version"], "2.0.0")
		self.assertEqual(apps["acme"]["commit"], "a" * 40)

	def test_pick_containers_groups_by_compose_project(self):
		def c(name, project=None, service=None):
			labels = {}
			if project:
				labels = {"com.docker.compose.project": project, "com.docker.compose.service": service}
			return {"Id": name, "Name": "/" + name, "Config": {"Labels": labels}}

		groups = self.mod.pick_containers(
			[
				c("p-queue", "erp", "queue-short"),
				c("p-backend", "erp", "backend"),
				c("p-db", "erp", "db"),
				c("solo"),
			]
		)
		self.assertEqual(list(groups), ["compose:erp", "container:solo"])
		self.assertEqual(groups["compose:erp"][0]["Id"], "p-backend")

	def test_discovers_docker_bench_through_docker_cli(self):
		"""A stub docker CLI: `ps`, `inspect`, and `exec` run against a local bench."""
		bench = make_bench(
			self.tmp / "container-bench",
			{"frappe": "16.3.0", "erpnext": "16.2.0"},
			["nxg.example.com"],
			site_answer={"nxg.example.com": ["frappe", "erpnext"]},
		)
		inspect = [
			{
				"Id": "abc123",
				"Name": "/erp-backend-1",
				"State": {"Running": True},
				"Config": {
					"Image": "thinknxg-erp:20261210",
					"WorkingDir": str(bench),
					"Labels": {
						"com.docker.compose.project": "erp",
						"com.docker.compose.service": "backend",
						"com.docker.compose.project.working_dir": "/home/erp",
					},
				},
			}
		]
		bin_dir = self.tmp / "bin"
		bin_dir.mkdir()
		(self.tmp / "inspect.json").write_text(json.dumps(inspect))
		_executable(
			bin_dir / "docker",
			"#!/bin/sh\n"
			'case "$1" in\n'
			"  ps) echo abc123 ;;\n"
			f'  inspect) cat "{self.tmp}/inspect.json" ;;\n'
			'  exec) shift; [ "$1" = "-i" ] && shift; shift; '
			f'if [ "$1" = test ]; then exec "$@"; else exec "{sys.executable}" "$2" "$3" "$4"; fi ;;\n'
			"esac\n",
		)
		old_path = os.environ["PATH"]
		os.environ["PATH"] = f"{bin_dir}:{old_path}"
		try:
			benches = self.mod.discover_docker(SCRIPT.read_text())
		finally:
			os.environ["PATH"] = old_path
		self.assertEqual(len(benches), 1)
		found = benches[0]
		self.assertEqual(found["deployment"], "Docker")
		self.assertEqual(found["key"], "compose:erp")
		self.assertEqual(found["container"], "erp-backend-1")
		self.assertEqual(found["docker_image"], "thinknxg-erp:20261210")
		self.assertEqual(found["framework_version"], "16.3.0")
		self.assertTrue(found["running"])
		self.assertEqual(found["sites"], [{"site": "nxg.example.com", "apps": ["frappe", "erpnext"]}])

	def test_stopped_compose_project_is_reported_as_stopped(self):
		bin_dir = self.tmp / "bin"
		bin_dir.mkdir()
		inspect = [
			{
				"Id": "x1",
				"Name": "/erp-backend-1",
				"State": {"Running": False},
				"Config": {
					"Image": "frappe/erpnext:v16",
					"Labels": {"com.docker.compose.project": "erp", "com.docker.compose.service": "backend"},
				},
			},
			{
				"Id": "x2",
				"Name": "/web-nginx-1",
				"State": {"Running": False},
				"Config": {"Image": "nginx", "Labels": {"com.docker.compose.project": "web"}},
			},
		]
		(self.tmp / "inspect.json").write_text(json.dumps(inspect))
		_executable(
			bin_dir / "docker",
			f'#!/bin/sh\ncase "$1" in ps) echo x1 x2 ;; inspect) cat "{self.tmp}/inspect.json" ;; *) exit 1 ;; esac\n',
		)
		old_path = os.environ["PATH"]
		os.environ["PATH"] = f"{bin_dir}:{old_path}"
		try:
			benches = self.mod.discover_docker("")
		finally:
			os.environ["PATH"] = old_path
		self.assertEqual([b["key"] for b in benches], ["compose:erp"], "the nginx project is not a bench")
		self.assertFalse(benches[0]["running"])
		self.assertEqual(benches[0]["sites"], [])

	def test_script_prints_marker_line(self):
		proc = subprocess.run(
			[sys.executable, str(SCRIPT), "--inside", str(make_bench(self.tmp / "b", {"frappe": "16"}, []))],
			capture_output=True,
			text=True,
			check=True,
		)
		self.assertTrue(proc.stdout.startswith("THINKNXG_DISCOVERY {"))


SCAN = {
	"benches": [
		{
			"key": "bench:/home/erp/frappe-bench",
			"deployment": "Bench",
			"bench_path": "/home/erp/frappe-bench",
			"owner": "erp",
			"running": True,
			"framework_version": "15.40.0",
			"apps": [
				{
					"app": "frappe",
					"version": "15.40.0",
					"branch": "version-15",
					"commit": "a" * 40,
					"repo_url": "",
				},
				{
					"app": "erpnext",
					"version": "15.30.0",
					"branch": "version-15",
					"commit": "b" * 40,
					"repo_url": "",
				},
				{
					"app": "hrms",
					"version": "15.1.0",
					"branch": "version-15",
					"commit": "c" * 40,
					"repo_url": "",
				},
			],
			"sites": [
				{"site": "erp.local", "apps": ["frappe", "erpnext", "old_app"]},
				{"site": "dev.local", "apps": None},
			],
		},
		{
			"key": "compose:bench-0032",
			"deployment": "Docker",
			"compose_project": "bench-0032",
			"bench_path": "/home/frappe/frappe-bench",
			"running": True,
			"apps": [{"app": "frappe"}],
			"sites": [{"site": "nxg.example.com", "apps": ["frappe"]}],
		},
		{"key": "compose:empty", "deployment": "Docker", "compose_project": "empty", "apps": [], "sites": []},
	]
}


class SiteImportTests(unittest.TestCase):
	def test_compose_project_name_matches_playbooks(self):
		self.assertEqual(site_import.compose_project_name("BENCH-0032"), "bench-0032")
		self.assertEqual(site_import.compose_project_name("my bench.1"), "my_bench_1")

	def test_repo_key(self):
		same = {
			"https://github.com/thinknxg/thinkNXG.git",
			"https://user:tok@github.com/thinknxg/thinknxg/",
			"git@github.com:thinknxg/thinkNXG.git",
			"ssh://git@github.com:22/thinknxg/thinkNXG",
		}
		self.assertEqual({site_import.repo_key(u) for u in same}, {"github.com/thinknxg/thinknxg"})

	def test_candidates(self):
		rows = site_import.candidates(
			SCAN,
			managed_benches={"bench-0032": "BENCH-0032"},
			imported={"bench:/home/erp/frappe-bench|erp.local": "IMP-00001"},
		)
		by_site = {r["site"]: r for r in rows}
		self.assertEqual(by_site["erp.local"]["imported_as"], "IMP-00001")
		self.assertEqual(by_site["erp.local"]["site_apps"], 3)
		self.assertIsNone(by_site["dev.local"]["site_apps"])
		self.assertEqual(by_site["nxg.example.com"]["managed_by"], "BENCH-0032")
		self.assertEqual(by_site[""]["id"], "", "a bench without sites is listed but cannot be picked")

	def test_site_record(self):
		values = site_import.site_record(SCAN, "bench:/home/erp/frappe-bench|erp.local")
		self.assertEqual(values["status"], "Running")
		self.assertEqual(values["bench_owner"], "erp")
		self.assertEqual(values["site_apps_known"], 1)
		apps = {a["app"]: a for a in values["apps"]}
		self.assertEqual(apps["erpnext"]["installed_on_site"], 1)
		self.assertEqual(apps["hrms"]["installed_on_site"], 0)
		self.assertEqual(apps["old_app"]["installed_on_site"], 1, "installed but missing from the bench")

	def test_site_record_unknown_site_apps(self):
		values = site_import.site_record(SCAN, "bench:/home/erp/frappe-bench|dev.local")
		self.assertEqual(values["site_apps_known"], 0)
		self.assertTrue(all(a["installed_on_site"] == 0 for a in values["apps"]))

	def test_site_record_missing(self):
		self.assertIsNone(site_import.site_record(SCAN, "bench:/nope|erp.local"))


if __name__ == "__main__":
	unittest.main()
