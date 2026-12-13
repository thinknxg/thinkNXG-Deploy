"""Host-side backup helper: artifacts, checksums, safe archives, deletion guards."""

import gzip
import importlib.util
import io
import json
import os
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPT = (
	Path(__file__).resolve().parents[1] / "thinknxg_deploy" / "utils" / "ansible" / "files" / "backup_ops.py"
)
spec = importlib.util.spec_from_file_location("backup_ops", SCRIPT)
ops = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ops)

SITE = "shop.example.test"
BID = "2026-12-13_020000"


def run(*argv):
	"""Run a sub-command; return (exit_code, payload)."""
	buf = io.StringIO()
	code = 0
	with redirect_stdout(buf):
		try:
			ops.main(list(argv))
		except SystemExit as exc:
			code = exc.code or 0
	line = [x for x in buf.getvalue().splitlines() if x.startswith(ops.MARK)][-1]
	return code, json.loads(line.split(" ", 1)[1])


def make_tar(path, members):
	"""members: list of (name, kind, payload) with kind file|dir|sym|hard|dev."""
	with tarfile.open(path, "w:gz") as tf:
		for name, kind, payload in members:
			info = tarfile.TarInfo(name)
			if kind == "file":
				data = payload or b"x"
				info.size = len(data)
				tf.addfile(info, io.BytesIO(data))
			elif kind == "dir":
				info.type = tarfile.DIRTYPE
				tf.addfile(info)
			elif kind == "sym":
				info.type = tarfile.SYMTYPE
				info.linkname = payload
				tf.addfile(info)
			elif kind == "hard":
				info.type = tarfile.LNKTYPE
				info.linkname = payload
				tf.addfile(info)
			elif kind == "dev":
				info.type = tarfile.CHRTYPE
				tf.addfile(info)


class Workspace(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.root = Path(self.tmp.name)

	def bench_output(self, db=True, with_files=True):
		src = self.root / "src"
		src.mkdir(exist_ok=True)
		if db:
			with gzip.open(src / f"20261213_020000-{SITE}-database.sql.gz", "wb") as fh:
				fh.write(b"CREATE TABLE t (id int);\n" * 50)
		if with_files:
			make_tar(
				src / f"20261213_020000-{SITE}-files.tgz",
				[
					(f"./{SITE}/public/files/", "dir", None),
					(f"./{SITE}/public/files/a.txt", "file", b"public"),
				],
			)
			make_tar(
				src / f"20261213_020000-{SITE}-private-files.tgz",
				[(f"./{SITE}/private/files/b.txt", "file", b"private")],
			)
		(src / f"20261213_020000-{SITE}-site_config_backup.json").write_text('{"db_name": "x"}')
		return src

	def collect(self, **kw):
		src = self.bench_output(**kw)
		return run(
			"collect", "--src", str(src), "--root", str(self.root / "onsite"), "--id", BID, "--site", SITE
		)


class CollectTests(Workspace):
	def test_onsite_database_public_and_private_artifacts(self):
		code, out = self.collect()
		self.assertEqual(code, 0)
		self.assertTrue(out["ok"] and out["verified"])
		folder = self.root / "onsite" / BID
		self.assertEqual(
			sorted(p.name for p in folder.iterdir()),
			[
				"database.sql.gz",
				"manifest.json",
				"private-files.tar.gz",
				"public-files.tar.gz",
				"site_config_backup.json",
			],
		)
		for name in ("database.sql.gz", "public-files.tar.gz", "private-files.tar.gz"):
			with gzip.open(folder / name) as fh:  # really gzip
				self.assertTrue(fh.read(10))
		self.assertEqual(out["total_size"], sum(c["size"] for c in out["components"].values()))
		self.assertEqual(oct((folder / "database.sql.gz").stat().st_mode & 0o777), "0o600")
		self.assertEqual(oct(folder.stat().st_mode & 0o777), "0o700")

	def test_plain_sql_and_tar_are_compressed(self):
		src = self.root / "src"
		src.mkdir()
		(src / f"x-{SITE}-database.sql").write_bytes(b"select 1;\n" * 10)
		plain = src / f"x-{SITE}-files.tar"
		with tarfile.open(plain, "w") as tf:
			info = tarfile.TarInfo(f"{SITE}/public/files/a.txt")
			info.size = 1
			tf.addfile(info, io.BytesIO(b"a"))
		code, out = run(
			"collect", "--src", str(src), "--root", str(self.root / "o"), "--id", BID, "--site", SITE
		)
		self.assertEqual(code, 0)
		self.assertEqual(set(out["components"]), {"database", "public"})
		with gzip.open(self.root / "o" / BID / "database.sql.gz") as fh:
			self.assertIn(b"select 1", fh.read())

	def test_missing_database_fails_and_leaves_no_partial_folder(self):
		code, out = self.collect(db=False)
		self.assertEqual(code, 1)
		self.assertFalse(out["ok"])
		self.assertEqual(list((self.root / "onsite").iterdir()), [])

	def test_existing_backup_is_never_overwritten(self):
		self.assertEqual(self.collect()[0], 0)
		self.assertEqual(self.collect()[0], 1)

	def test_invalid_backup_id_is_refused(self):
		src = self.bench_output()
		code, _ = run(
			"collect", "--src", str(src), "--root", str(self.root / "o"), "--id", "../../etc", "--site", SITE
		)
		self.assertEqual(code, 1)


class VerifyTests(Workspace):
	def setUp(self):
		super().setUp()
		self.collect()
		self.folder = self.root / "onsite" / BID

	def test_valid_backup_verifies(self):
		code, out = run("verify", "--dir", str(self.folder))
		self.assertEqual(code, 0)
		self.assertTrue(out["ok"])

	def test_corrupted_file_is_detected(self):
		path = self.folder / "database.sql.gz"
		path.write_bytes(path.read_bytes()[:-20])  # truncate
		code, out = run("verify", "--dir", str(self.folder))
		self.assertEqual(code, 1)
		self.assertNotEqual(out["components"]["database"], "ok")

	def test_modified_file_with_same_size_is_detected(self):
		path = self.folder / "public-files.tar.gz"
		data = bytearray(path.read_bytes())
		data[-1] ^= 0xFF
		path.write_bytes(bytes(data))
		code, out = run("verify", "--dir", str(self.folder))
		self.assertEqual(code, 1)
		self.assertFalse(out["ok"])

	def test_missing_manifest_is_an_invalid_backup(self):
		(self.folder / "manifest.json").unlink()
		code, out = run("verify", "--dir", str(self.folder))
		self.assertEqual(code, 1)
		self.assertIn("manifest", out["error"])


class ArchiveSafetyTests(Workspace):
	def scan(self, members, kind="public"):
		path = self.root / "t.tar.gz"
		make_tar(path, members)
		return ops.tar_scan(str(path), SITE, kind)

	def test_relative_layout_strip_zero(self):
		self.assertEqual(self.scan([(f"{SITE}/public/files/a", "file", None)])["strip"], 0)

	def test_dot_prefix_layout(self):
		self.assertEqual(self.scan([(f"./{SITE}/public/files/a", "file", None)])["strip"], 0)

	def test_absolute_looking_layout_reports_strip(self):
		name = f"home/frappe/frappe-bench/sites/{SITE}/public/files/a"
		self.assertEqual(self.scan([(name, "file", None)])["strip"], 4)

	def test_rejects_absolute_paths(self):
		with self.assertRaises(ops.OpsError):
			self.scan([(f"/etc/{SITE}/public/files/a", "file", None)])

	def test_rejects_path_traversal(self):
		with self.assertRaises(ops.OpsError):
			self.scan([(f"{SITE}/public/files/../../../etc/passwd", "file", None)])

	def test_rejects_files_outside_the_site_files_folder(self):
		with self.assertRaises(ops.OpsError):
			self.scan([(f"{SITE}/site_config.json", "file", None)])
		with self.assertRaises(ops.OpsError):
			self.scan([(f"{SITE}/private/files/a", "file", None)], kind="public")

	def test_rejects_symlink_that_leaves_the_files_folder(self):
		with self.assertRaises(ops.OpsError):
			self.scan([(f"{SITE}/public/files/link", "sym", "../../../site_config.json")])
		with self.assertRaises(ops.OpsError):
			self.scan([(f"{SITE}/public/files/link", "sym", "/etc/passwd")])

	def test_allows_symlink_inside_the_files_folder(self):
		self.scan([(f"{SITE}/public/files/a", "file", None), (f"{SITE}/public/files/ln", "sym", "a")])

	def test_rejects_hard_links_and_devices(self):
		with self.assertRaises(ops.OpsError):
			self.scan([(f"{SITE}/public/files/h", "hard", "/etc/passwd")])
		with self.assertRaises(ops.OpsError):
			self.scan([(f"{SITE}/public/files/d", "dev", None)])

	def test_rejects_corrupt_archive(self):
		path = self.root / "bad.tar.gz"
		path.write_bytes(b"not a tar at all")
		with self.assertRaises(ops.OpsError):
			ops.tar_scan(str(path), SITE, "public")


class DeleteAndCleanTests(Workspace):
	def setUp(self):
		super().setUp()
		self.collect()
		self.onsite = self.root / "onsite"

	def test_delete_removes_only_the_selected_backup(self):
		other = "2026-12-14_020000"
		src = self.bench_output()
		run("collect", "--src", str(src), "--root", str(self.onsite), "--id", other, "--site", SITE)
		code, out = run("delete", "--root", str(self.onsite), "--id", BID)
		self.assertEqual((code, out["deleted"]), (0, True))
		self.assertFalse((self.onsite / BID).exists())
		self.assertTrue((self.onsite / other).exists())

	def test_delete_refuses_traversal_and_foreign_folders(self):
		for bad in ("../x", "..", "2026-12-13_020000/../..", "not-an-id"):
			code, _ = run("delete", "--root", str(self.onsite), "--id", bad)
			self.assertEqual(code, 1, bad)
		(self.onsite / "2026-01-01_000000").mkdir()  # a folder that is not a finished backup
		code, _ = run("delete", "--root", str(self.onsite), "--id", "2026-01-01_000000")
		self.assertEqual(code, 1)
		self.assertTrue((self.onsite / "2026-01-01_000000").exists())

	def test_delete_of_unknown_backup_is_a_noop(self):
		code, out = run("delete", "--root", str(self.onsite), "--id", "2020-01-01_000000")
		self.assertEqual((code, out["deleted"]), (0, False))

	def test_old_partial_folders_are_cleaned_but_finished_backups_are_not(self):
		partial = self.onsite / "2026-12-12_020000.partial"
		partial.mkdir()
		old = partial.stat().st_mtime - 3 * 86400
		os.utime(partial, (old, old))
		fresh = self.onsite / "2026-12-13_030000.partial"
		fresh.mkdir()
		_, out = run("clean-partials", "--root", str(self.onsite), "--older-than-hours", "24")
		self.assertEqual(out["removed"], ["2026-12-12_020000.partial"])
		self.assertTrue(fresh.exists() and (self.onsite / BID).exists())

	def test_unstage_validates_the_name(self):
		stage = self.root / "stage"
		(stage / "RST-00001").mkdir(parents=True)
		self.assertEqual(run("unstage", "--root", str(stage), "--name", "../x")[0], 1)
		code, out = run("unstage", "--root", str(stage), "--name", "RST-00001")
		self.assertEqual((code, out["removed"]), (0, True))

	def test_space_reports_free_megabytes(self):
		code, out = run("space", "--path", str(self.root / "newdir"))
		self.assertEqual(code, 0)
		self.assertGreater(out["free_mb"], 0)


class PruneLegacyTests(Workspace):
	IDS = ("20261201010101", "20261202010101", "20261203010101", "20261204010101", "20261205010101")

	def setUp(self):
		super().setUp()
		self.backups = self.root / "backups"
		for i in self.IDS:
			d = self.backups / i
			d.mkdir(parents=True)
			(d / "db.sql.gz").write_bytes(b"x" * 100)
		# things that must never be touched
		(self.backups / "onsite" / BID).mkdir(parents=True)
		(self.backups / "restore-staging").mkdir()
		(self.backups / "notes").mkdir()
		(self.backups / "20261299").mkdir()
		(self.backups / "20261206010101").write_text("a file, not a folder")

	def prune(self, keep=2, protect=""):
		return run("prune-legacy", "--root", str(self.backups), "--keep", str(keep), "--protect", protect)

	def test_keeps_the_newest_and_deletes_the_rest(self):
		code, out = self.prune(2)
		self.assertEqual(code, 0)
		self.assertEqual(out["removed"], list(self.IDS[2::-1]))
		self.assertEqual(out["freed_bytes"], 300)
		left = sorted(p.name for p in self.backups.iterdir() if p.name[:2] == "20" and p.is_dir())
		self.assertEqual(left, ["20261204010101", "20261205010101", "20261299"])

	def test_protected_backups_survive(self):
		code, out = self.prune(1, "20261201010101,20261203010101")
		self.assertEqual(code, 0)
		self.assertEqual(sorted(out["removed"]), ["20261202010101", "20261204010101"])
		self.assertEqual(sorted(out["skipped"]), ["20261201010101", "20261203010101"])
		self.assertTrue((self.backups / "20261201010101").exists())

	def test_other_folders_and_files_are_never_touched(self):
		self.prune(1)
		for name in ("onsite", "restore-staging", "notes", "20261299", "20261206010101"):
			self.assertTrue((self.backups / name).exists(), name)
		self.assertTrue((self.backups / "onsite" / BID).exists())

	def test_symlinked_folders_are_not_followed(self):
		outside = self.root / "outside"
		outside.mkdir()
		(outside / "keep.txt").write_text("precious")
		(self.backups / "20261100000000").symlink_to(outside)
		self.prune(1)
		self.assertTrue((outside / "keep.txt").exists())

	def test_invalid_arguments_are_refused(self):
		self.assertEqual(self.prune(0)[0], 1)
		self.assertEqual(self.prune(2, "../etc")[0], 1)
		self.assertEqual(len([p for p in self.backups.iterdir() if p.name in self.IDS]), 5)

	def test_nothing_to_prune_and_missing_folder(self):
		self.assertEqual(self.prune(10)[1]["removed"], [])
		code, out = run("prune-legacy", "--root", str(self.root / "none"), "--keep", "3")
		self.assertEqual((code, out["removed"]), (0, []))
