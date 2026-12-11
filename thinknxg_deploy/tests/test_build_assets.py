"""Tests for the files shipped to the build server: the compose template and
the in-image manifest / commit pinning script."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import jinja2
import yaml

from thinknxg_deploy.stack import catalog

ANSIBLE_DIR = Path(__file__).resolve().parents[1] / "thinknxg_deploy" / "utils" / "ansible"
TEMPLATE = ANSIBLE_DIR / "templates" / "stack-compose.yml.j2"
MANIFEST_SCRIPT = ANSIBLE_DIR / "files" / "stack_manifest.py"


def render_compose(version: str, ssl: bool) -> dict:
	recipe = catalog.get_framework_version(version)
	env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
	text = env.from_string(TEMPLATE.read_text()).render(
		docker_image="registry.example.com/acme-stack:20261201120000",
		frappe_version_label=recipe["version"],
		mariadb_image=recipe["mariadb_image"],
		mariadb_args=[a for a in recipe["mariadb_args"].splitlines() if a.strip()],
		mariadb_healthcheck=recipe["mariadb_healthcheck"],
		redis_image=recipe["redis_image"],
		ssl_enabled=int(ssl),
		site_url="erp.example.com",
		bench_name="acme",
	)
	return yaml.safe_load(text)


class TestComposeTemplate(unittest.TestCase):
	def test_renders_for_every_version_and_ssl_mode(self):
		for version in ("version-15", "version-16"):
			recipe = catalog.get_framework_version(version)
			for ssl in (False, True):
				with self.subTest(version=version, ssl=ssl):
					compose = render_compose(version, ssl)
					services = compose["services"]
					for name in (
						"backend",
						"frontend",
						"websocket",
						"queue-short",
						"queue-long",
						"scheduler",
					):
						self.assertEqual(
							services[name]["image"], "registry.example.com/acme-stack:20261201120000"
						)
					self.assertEqual(services["db"]["image"], recipe["mariadb_image"])
					self.assertIn(recipe["mariadb_args"].splitlines()[0], services["db"]["command"])
					self.assertEqual(services["db"]["healthcheck"]["test"][1], recipe["mariadb_healthcheck"])
					self.assertEqual(services["redis-queue"]["image"], recipe["redis_image"])
					labels = " ".join(services["frontend"]["labels"])
					self.assertIn("-http.rule=Host(${SITES", labels)
					self.assertEqual("tls.certresolver=le" in labels, ssl)
					self.assertEqual("redirectscheme" in labels, ssl)

	def test_version_16_recipe(self):
		compose = render_compose("version-16", ssl=True)
		db = compose["services"]["db"]
		self.assertEqual(db["image"], "mariadb:11.8")
		self.assertIn("--innodb-snapshot-isolation=OFF", db["command"])

	def test_no_secrets_in_template(self):
		text = TEMPLATE.read_text()
		self.assertNotIn("admin_password", text)
		self.assertNotIn("db_password", text)


def _git(cwd, *args):
	return subprocess.run(
		["git", "-C", str(cwd), *args],
		check=True,
		capture_output=True,
		text=True,
		env={
			**os.environ,
			"GIT_AUTHOR_NAME": "t",
			"GIT_AUTHOR_EMAIL": "t@e",
			"GIT_COMMITTER_NAME": "t",
			"GIT_COMMITTER_EMAIL": "t@e",
		},
	).stdout.strip()


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestStackManifest(unittest.TestCase):
	def setUp(self):
		self.tmp = Path(tempfile.mkdtemp(prefix="thinknxg-manifest-"))
		self.addCleanup(shutil.rmtree, self.tmp)
		self.bench = self.tmp / "bench"
		(self.bench / "apps").mkdir(parents=True)
		self.bin = self.tmp / "bin"
		self.bin.mkdir()
		self.bench_log = self.tmp / "bench.log"
		fake_bench = self.bin / "bench"
		fake_bench.write_text(f'#!/bin/sh\necho "$@" >> "{self.bench_log}"\n')
		fake_bench.chmod(fake_bench.stat().st_mode | stat.S_IEXEC)

	def make_app(self, package, versions):
		"""Create an upstream repo with one commit per version and clone it like bench does."""
		upstream = self.tmp / "upstream" / package
		(upstream / package).mkdir(parents=True)
		_git(upstream, "init", "-q", "-b", "develop")
		_git(upstream, "config", "uploadpack.allowReachableSHA1InWant", "true")
		commits = []
		for version in versions:
			(upstream / package / "__init__.py").write_text(f'__version__ = "{version}"\n')
			_git(upstream, "add", "-A")
			_git(upstream, "commit", "-q", "-m", version)
			commits.append(_git(upstream, "rev-parse", "HEAD"))
		clone = self.bench / "apps" / package
		subprocess.run(
			["git", "clone", "-q", "--origin", "upstream", f"file://{upstream}", str(clone)], check=True
		)
		return f"file://{upstream}", commits

	def run_script(self, entries, framework_commit=""):
		apps_json = self.tmp / "apps.json"
		apps_json.write_text(json.dumps(entries))
		env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "GIT_ALLOW_PROTOCOL": "file"}
		out = subprocess.run(
			[sys.executable, str(MANIFEST_SCRIPT), str(apps_json), str(self.bench), framework_commit],
			check=True,
			capture_output=True,
			text=True,
			env=env,
		).stdout
		return json.loads(out.strip().splitlines()[-1])

	def test_manifest_without_pins_builds_assets_once(self):
		url, commits = self.make_app("acme_app", ["1.0.0", "1.1.0"])
		manifest = self.run_script([{"url": url, "branch": "develop"}])
		app = manifest["apps"][0]
		self.assertEqual(app["app"], "acme_app")
		self.assertEqual(app["commit"], commits[-1])
		self.assertEqual(app["version"], "1.1.0")
		self.assertFalse(app["pinned"])
		# bench init runs with --skip-assets, so assets are compiled here, once,
		# and no requirements are reinstalled.
		self.assertEqual(self.bench_log.read_text().splitlines(), ["build"])
		self.assertTrue((self.bench / "thinknxg-build.json").exists())

	def test_pins_to_previous_commit_and_rebuilds(self):
		url, commits = self.make_app("acme_app", ["1.0.0", "1.1.0"])
		manifest = self.run_script([{"url": url, "branch": "develop", "commit": commits[0]}])
		app = manifest["apps"][0]
		self.assertEqual(app["commit"], commits[0])
		self.assertEqual(app["version"], "1.0.0")
		self.assertTrue(app["pinned"])
		# Only the app that moved is reinstalled, and assets compile once.
		self.assertEqual(self.bench_log.read_text().splitlines(), ["setup requirements acme_app", "build"])

	def test_framework_commit_pins_frappe(self):
		_url, commits = self.make_app("frappe", ["16.0.0", "16.1.0"])
		manifest = self.run_script([], framework_commit=commits[0])
		self.assertEqual(manifest["apps"][0]["commit"], commits[0])

	def test_credentials_removed_from_manifest(self):
		self.make_app("acme_app", ["1.0.0"])
		clone = self.bench / "apps" / "acme_app"
		secret_url = "https://x-access-token:ghp_secret123@github.com/acme/acme_app.git"
		_git(clone, "remote", "set-url", "upstream", secret_url)
		manifest = self.run_script([])
		self.assertEqual(manifest["apps"][0]["repo_url"], "https://github.com/acme/acme_app")
		self.assertNotIn("ghp_secret123", (self.bench / "thinknxg-build.json").read_text())

	def test_ssh_alias_mapped_back_to_real_repository(self):
		self.make_app("acme_app", ["1.0.0"])
		bundle = self.tmp / "ssh_bundle.json"
		bundle.write_text(
			json.dumps(
				{
					"hosts": [
						{"alias": "thinknxg-acme-app", "display_url": "ssh://git@github.com/acme/acme_app"}
					]
				}
			)
		)
		_git(
			self.bench / "apps" / "acme_app",
			"remote",
			"set-url",
			"upstream",
			"ssh://git@thinknxg-acme-app/acme/acme_app.git",
		)
		apps_json = self.tmp / "apps.json"
		apps_json.write_text("[]")
		out = subprocess.run(
			[sys.executable, str(MANIFEST_SCRIPT), str(apps_json), str(self.bench), "", str(bundle)],
			check=True,
			capture_output=True,
			text=True,
			env={**os.environ, "THINKNXG_SKIP_BUILD": "1"},
		).stdout
		app = json.loads(out.strip().splitlines()[-1])["apps"][0]
		self.assertEqual(app["repo_url"], "ssh://git@github.com/acme/acme_app")

	def test_containerfile_compiles_assets_once_with_cache(self):
		"""bench init skips assets (stack_manifest compiles them once) and keeps download caches."""
		text = (ANSIBLE_DIR / "files" / "Containerfile").read_text()
		self.assertIn("--skip-assets", text)
		self.assertIn("type=cache,id=thinknxg-build-cache,target=/home/frappe/.cache", text)

	def test_containerfile_keeps_ssh_keys_out_of_layers(self):
		text = (ANSIBLE_DIR / "files" / "Containerfile").read_text()
		self.assertIn("id=ssh_bundle", text)
		self.assertIn('rm -rf "${SSH_DIR}"', text)
		self.assertIn("trap", text)
		self.assertNotIn("COPY ssh", text)

	def test_rejects_invalid_commit(self):
		url, _ = self.make_app("acme_app", ["1.0.0"])
		with self.assertRaises(subprocess.CalledProcessError):
			self.run_script([{"url": url, "branch": "develop", "commit": "abc; rm -rf /"}])


if __name__ == "__main__":
	unittest.main()


class QueryArgumentTests(unittest.TestCase):
	def test_no_backticks_in_query_arguments(self):
		"""Frappe v16's query builder rejects backtick-quoted names in order_by/fields/group_by.

		Regression: /self-host failed with "Order By has invalid backtick notation: `order`".
		"""
		import re
		from pathlib import Path

		app_root = Path(__file__).resolve().parents[1]
		pattern = re.compile(r"""\b(order_by|group_by|fields|pluck)\s*=\s*[\[(]?[^\n]*`""")
		offenders = []
		for path in app_root.rglob("*.py"):
			if "tests" in path.parts:
				continue
			for number, line in enumerate(path.read_text().splitlines(), 1):
				if pattern.search(line):
					offenders.append(f"{path.relative_to(app_root)}:{number}")
		self.assertEqual(offenders, [])


class BrandingTests(unittest.TestCase):
	"""User-facing text says thinkNXG / thinkNXG ERP, not Frappe / ERPNext.

	Allowed: the upstream catalog entries (the real upstream projects and their
	publisher), internal record IDs and HTTP header names.
	"""

	ALLOWED = (
		"X-Frappe-CSRF-Token",
		'"name": "Add Frappe Apps"',
		'"step": "Add Frappe Apps"',
	)
	ALLOWED_PY_STRINGS = frozenset({"Frappe", "ERPNext", "Frappe Technologies"})

	def test_no_frappe_or_erpnext_in_visible_text(self):
		import ast
		import re
		from pathlib import Path

		app_root = Path(__file__).resolve().parents[1]
		word = re.compile(r"\b(Frappe|ERPNext)\b")
		offenders = []
		for path in app_root.rglob("*"):
			if not path.is_file() or "tests" in path.parts or "__pycache__" in path.parts:
				continue
			rel = path.relative_to(app_root)
			if path.suffix in (".html", ".js", ".json", ".svg"):
				if path.name.startswith("frappe-version-") or "fixtures" in path.parts:
					continue  # superseded badges kept for old links; fixtures hold record data
				for number, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
					if word.search(line) and not any(a in line for a in self.ALLOWED):
						offenders.append(f"{rel}:{number}: {line.strip()[:100]}")
			elif path.suffix == ".py" and "patches" not in path.parts:
				tree = ast.parse(path.read_text())
				docstrings = {
					id(node.body[0].value)
					for node in ast.walk(tree)
					if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
					and node.body
					and isinstance(node.body[0], ast.Expr)
					and isinstance(node.body[0].value, ast.Constant)
				}
				for node in ast.walk(tree):
					if (
						isinstance(node, ast.Constant)
						and isinstance(node.value, str)
						and id(node) not in docstrings
						and word.search(node.value)
						and node.value not in self.ALLOWED_PY_STRINGS
					):
						offenders.append(f"{rel}:{node.lineno}: {node.value[:100]}")
		self.assertEqual(offenders, [])


class SitePasswordMoveTests(unittest.TestCase):
	"""The doctype rename must carry the encrypted site passwords along."""

	def test_patch_is_registered_after_model_sync(self):
		patches = (Path(__file__).resolve().parents[1] / "patches.txt").read_text()
		post = patches.split("[post_model_sync]", 1)[1]
		self.assertIn("thinknxg_deploy.patches.v1_1.move_site_passwords", post)

	def test_moves_passwords_without_overwriting(self):
		import sqlite3
		import sys
		import types

		from pypika import Query, Table

		db = sqlite3.connect(":memory:")
		db.execute("create table __Auth (doctype text, name text, fieldname text, password text)")
		db.executemany(
			"insert into __Auth values (?,?,?,?)",
			[
				("Frappe Site", "BENCH-0032", "db_password", "old-db"),
				("Frappe Site", "BENCH-0032", "admin_password", "old-admin"),
				("Frappe Site", "BENCH-0040", "db_password", "stale"),
				("thinkNXG Site", "BENCH-0040", "db_password", "kept"),
			],
		)

		class Runnable:
			def __init__(self, query):
				self.query = query

			def __getattr__(self, attr):
				value = getattr(self.query, attr)
				if callable(value):
					return lambda *a, **k: Runnable(value(*a, **k))
				return value

			def run(self, as_dict=False):
				cur = db.execute(self.query.get_sql(quote_char='"'))
				rows = cur.fetchall()
				if as_dict:
					cols = [c[0] for c in cur.description]
					return [frappe_dict(zip(cols, r, strict=True)) for r in rows]
				return rows

		class frappe_dict(dict):
			__getattr__ = dict.get

		fake = types.ModuleType("frappe")
		fake.qb = types.SimpleNamespace(
			Table=Table,
			from_=lambda t: Runnable(Query.from_(t)),
			update=lambda t: Runnable(Query.update(t)),
		)
		sys.modules["frappe"] = fake
		try:
			sys.modules.pop("thinknxg_deploy.patches.v1_1.move_site_passwords", None)
			from thinknxg_deploy.patches.v1_1 import move_site_passwords

			move_site_passwords.move_passwords()
		finally:
			sys.modules.pop("frappe", None)
			sys.modules.pop("thinknxg_deploy.patches.v1_1.move_site_passwords", None)

		rows = set(db.execute("select doctype, name, fieldname, password from __Auth"))
		self.assertIn(("thinkNXG Site", "BENCH-0032", "db_password", "old-db"), rows)
		self.assertIn(("thinkNXG Site", "BENCH-0032", "admin_password", "old-admin"), rows)
		self.assertIn(("thinkNXG Site", "BENCH-0040", "db_password", "kept"), rows)
		self.assertNotIn(("thinkNXG Site", "BENCH-0040", "db_password", "stale"), rows)


class CatalogOrderQueryTests(unittest.TestCase):
	"""Frappe replaces pypika's Selectable.field() with a PseudoColumn named
	"field" (frappe/query_builder/__init__.py), so code must never call
	table.field(...). Reproduce that override and build the real query."""

	def test_order_column_query_works_with_frappes_override(self):
		import pypika
		from pypika import MySQLQuery, Table
		from pypika.terms import Field, PseudoColumn
		from pypika.utils import ignore_copy

		selectable = pypika.queries.Selectable
		saved = {name: selectable.__dict__[name] for name in ("field", "__getattr__", "__getitem__")}
		# The same three overrides as frappe/query_builder/__init__.py (v15 and v16).
		selectable.__getattr__ = ignore_copy(lambda table, x: Field(x, table=table))
		selectable.__getitem__ = ignore_copy(lambda table, x: Field(x, table=table))
		selectable.field = PseudoColumn("field")
		try:
			with self.assertRaises(TypeError):
				Table("tabApps").field("order")  # what crashed /self-host
			apps = Table("tabApps")
			sql = (
				MySQLQuery.from_(apps).select(apps.name, Field("order", table=apps), apps.app_name).get_sql()
			)
		finally:
			for name, value in saved.items():
				setattr(selectable, name, value)
		self.assertEqual(sql, "SELECT `name`,`order`,`app_name` FROM `tabApps`")

	def test_no_table_field_calls_in_app_code(self):
		app_dir = Path(__file__).resolve().parents[1]
		offenders = [
			str(path.relative_to(app_dir))
			for path in app_dir.rglob("*.py")
			if "tests" not in path.parts and ".field(" in path.read_text()
		]
		self.assertEqual(offenders, [])


class LogoutLinkTests(unittest.TestCase):
	"""Frappe v16 accepts web_logout only as POST; a plain link must use /logout."""

	def test_no_get_logout_links(self):
		app_dir = Path(__file__).resolve().parents[1]
		offenders = [
			str(path.relative_to(app_dir))
			for pattern in ("*.html", "*.js", "*.py")
			for path in app_dir.rglob(pattern)
			if "tests" not in path.parts
			and "node_modules" not in path.parts
			and "cmd=web_logout" in path.read_text()
		]
		self.assertEqual(offenders, [])
