"""Offsite storage: AWS and Hetzner configuration, multipart flow against a real S3 API (moto)."""

import importlib.util
import io
import json
import socket
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path

import boto3
import pytest

from thinknxg_deploy.backup import s3

pytest.importorskip("moto")
from moto.server import ThreadedMotoServer

OPS = (
	Path(__file__).resolve().parents[1] / "thinknxg_deploy" / "utils" / "ansible" / "files" / "backup_ops.py"
)
spec = importlib.util.spec_from_file_location("backup_ops_s3", OPS)
ops = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ops)

SITE = "shop.example.test"
BID = "2026-12-13_020000"


def free_port():
	with socket.socket() as sock:
		sock.bind(("127.0.0.1", 0))
		return sock.getsockname()[1]


def cfg(**kw):
	base = {
		"bucket": "backups-bucket",
		"access_key": "AKIAEXAMPLE",
		"secret_key": "super-secret-value",
		"region": "us-east-1",
	}
	base.update(kw)
	return s3.S3Config(**base)


class ConfigTests(unittest.TestCase):
	def test_aws_s3_needs_no_endpoint(self):
		cfg().validate()
		url = s3.Storage(cfg()).presign_get("backups/x/y.gz", "y.gz")
		self.assertEqual(urllib.parse.urlparse(url).hostname, "backups-bucket.s3.amazonaws.com")

	def test_hetzner_uses_its_own_endpoint_and_region(self):
		c = cfg(
			provider="Hetzner Object Storage",
			endpoint_url="https://fsn1.your-objectstorage.com",
			region="fsn1",
		)
		c.validate()
		host = urllib.parse.urlparse(s3.Storage(c).presign_get("backups/x/y.gz", "y.gz")).hostname
		self.assertEqual(host, "backups-bucket.fsn1.your-objectstorage.com")

	def test_path_style_addressing_for_providers_that_need_it(self):
		c = cfg(provider="Other S3-compatible", endpoint_url="https://s3.example.org", path_style=True)
		url = urllib.parse.urlparse(s3.Storage(c).presign_get("k", "k.gz"))
		self.assertEqual(url.hostname, "s3.example.org")
		self.assertTrue(url.path.startswith("/backups-bucket/"))

	def test_incomplete_settings_are_refused_without_leaking_values(self):
		with self.assertRaises(s3.StorageError) as ctx:
			cfg(bucket="", secret_key="").validate()
		self.assertIn("bucket", str(ctx.exception))
		with self.assertRaises(s3.StorageError):
			cfg(provider="Hetzner Object Storage").validate()  # needs an endpoint
		with self.assertRaises(s3.StorageError):
			cfg(endpoint_url="http://insecure.example.com").validate()
		with self.assertRaises(s3.StorageError):
			cfg(part_size_mb=1).validate()

	def test_secret_is_removed_from_error_messages(self):
		storage = s3.Storage(cfg())
		err = storage._wrap(Exception("denied for super-secret-value and AKIAEXAMPLE"))
		self.assertNotIn("super-secret-value", str(err))
		self.assertNotIn("AKIAEXAMPLE", str(err))

	def test_server_side_encryption_arguments(self):
		self.assertEqual(s3.Storage(cfg(sse="AES256"))._sse_args(), {"ServerSideEncryption": "AES256"})
		self.assertEqual(
			s3.Storage(cfg(sse="aws:kms", kms_key_id="k1"))._sse_args(),
			{"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": "k1"},
		)
		self.assertEqual(s3.Storage(cfg())._sse_args(), {})


class KeyAndPartTests(unittest.TestCase):
	def test_object_key_layout(self):
		self.assertEqual(
			s3.object_key("backups", SITE, BID, "database.sql.gz"),
			f"backups/{SITE}/2026/12/{BID}/database.sql.gz",
		)

	def test_object_key_cannot_escape_the_prefix(self):
		key = s3.object_key("backups/", "../../evil/site", BID, "database.sql.gz")
		self.assertNotIn("..", key.split("/"))
		self.assertTrue(key.startswith("backups/"))
		with self.assertRaises(s3.StorageError):
			s3.object_key("backups", SITE, "../../x", "f")

	def test_part_planning_respects_s3_limits(self):
		mb = 1024 * 1024
		self.assertEqual(s3.plan_parts(1, 16 * mb), (16 * mb, 1))
		self.assertEqual(s3.plan_parts(40 * mb, 16 * mb), (16 * mb, 3))
		self.assertEqual(s3.plan_parts(10, 1)[0], 5 * mb)  # never below the 5 MB minimum
		size = 200 * 1024 * mb  # 200 GB
		part, count = s3.plan_parts(size, 16 * mb)
		self.assertLessEqual(count, s3.MAX_PARTS)
		self.assertGreaterEqual(part * count, size)

	def test_lifecycle_policy_expires_only_noncurrent_versions(self):
		policy = s3.lifecycle_policy("backups", 30)
		rule = policy["Rules"][0]
		self.assertEqual(rule["NoncurrentVersionExpiration"], {"NoncurrentDays": 30})
		self.assertNotIn("Expiration", rule)  # current backup objects are never expired by this rule
		self.assertEqual(rule["Filter"], {"Prefix": "backups/"})
		self.assertEqual(rule["AbortIncompleteMultipartUpload"], {"DaysAfterInitiation": 7})
		with self.assertRaises(s3.StorageError):
			s3.lifecycle_policy("backups", 0)


class PipelineTests(unittest.TestCase):
	"""Collect -> multipart upload through signed URLs -> verify -> signed download."""

	@classmethod
	def setUpClass(cls):
		cls.port = free_port()
		cls.server = ThreadedMotoServer(ip_address="127.0.0.1", port=cls.port, verbose=False)
		cls.server.start()
		cls.endpoint = f"http://127.0.0.1:{cls.port}"

	@classmethod
	def tearDownClass(cls):
		cls.server.stop()

	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.root = Path(self.tmp.name)
		self.raw = boto3.client(
			"s3",
			endpoint_url=self.endpoint,
			aws_access_key_id="testing",
			aws_secret_access_key="testing-secret",
			region_name="us-east-1",
		)
		self.bucket = "bk-" + self.root.name.lower().replace("_", "-")[-20:]
		self.raw.create_bucket(Bucket=self.bucket)
		self.config = s3.S3Config(
			provider="Other S3-compatible",
			endpoint_url=self.endpoint,
			bucket=self.bucket,
			access_key="testing",
			secret_key="testing-secret",
			region="us-east-1",
			path_style=True,
		)
		self.storage = s3.Storage(self.config)

	def make_files(self, big=0):
		folder = self.root / BID
		folder.mkdir()
		(folder / "database.sql.gz").write_bytes(b"db" * 1000)
		(folder / "public-files.tar.gz").write_bytes(b"pub" * (big or 100))
		(folder / "private-files.tar.gz").write_bytes(b"prv" * 100)
		return folder

	def run_ops(self, *argv):
		buf = io.StringIO()
		code = 0
		with redirect_stdout(buf):
			try:
				ops.main(list(argv))
			except SystemExit as exc:
				code = exc.code or 0
		line = [x for x in buf.getvalue().splitlines() if x.startswith(ops.MARK)][-1]
		return code, json.loads(line.split(" ", 1)[1])

	def upload_all(self, folder, part_mb=5):
		plan = {"timeout": 20, "components": {}}
		pending = {}
		for key, name in ops.FILES.items():
			size = (folder / name).stat().st_size
			part_size, count = s3.plan_parts(size, part_mb * 1024 * 1024)
			obj = s3.object_key("backups", SITE, BID, name)
			upload_id = self.storage.start_upload(obj, "abc123")
			pending[key] = (obj, upload_id, size)
			plan["components"][key] = {
				"part_size": part_size,
				"parts": self.storage.presign_parts(obj, upload_id, count),
			}
		plan_file = self.root / "plan.json"
		plan_file.write_text(json.dumps(plan))
		return pending, plan_file

	def test_upload_verify_and_download_roundtrip(self):
		folder = self.make_files()
		pending, plan_file = self.upload_all(folder)
		code, out = self.run_ops("upload", "--dir", str(folder), "--plan", str(plan_file))
		self.assertEqual(code, 0)
		for key, (obj, upload_id, size) in pending.items():
			self.storage.complete(obj, upload_id, out["etags"][key])
			self.assertTrue(self.storage.verify_object(obj, size))
			self.assertFalse(self.storage.verify_object(obj, size + 1))
		head = self.raw.head_object(Bucket=self.bucket, Key=pending["database"][0])
		self.assertEqual(head["Metadata"]["sha256"], "abc123")
		# signed download streams back identical bytes and verifies size and checksum
		sha = ops.sha256_file(str(folder / "database.sql.gz"))
		dl = {
			"site": SITE,
			"timeout": 20,
			"downloads": [
				{
					"component": "database",
					"url": self.storage.presign_get(pending["database"][0], "database.sql.gz"),
					"size": pending["database"][2],
					"sha256": sha,
				}
			],
		}
		(self.root / "dl.json").write_text(json.dumps(dl))
		code, _ = self.run_ops(
			"fetch", "--dir", str(self.root / "restored"), "--plan", str(self.root / "dl.json")
		)
		self.assertEqual(code, 0)
		self.assertEqual(
			(self.root / "restored" / "database.sql.gz").read_bytes(),
			(folder / "database.sql.gz").read_bytes(),
		)
		manifest = json.loads((self.root / "restored" / "manifest.json").read_text())
		self.assertEqual(manifest["site"], SITE)

	def test_large_file_uses_several_parts(self):
		folder = self.make_files(big=2_500_000)  # 7.5 MB -> 2 parts of 5 MB
		pending, plan_file = self.upload_all(folder)
		self.assertEqual(len(json.loads(plan_file.read_text())["components"]["public"]["parts"]), 2)
		code, out = self.run_ops("upload", "--dir", str(folder), "--plan", str(plan_file))
		self.assertEqual(code, 0)
		obj, upload_id, size = pending["public"]
		self.storage.complete(obj, upload_id, out["etags"]["public"])
		self.assertTrue(self.storage.verify_object(obj, size))

	def test_download_with_wrong_checksum_is_rejected_and_not_kept(self):
		folder = self.make_files()
		pending, plan_file = self.upload_all(folder)
		code, out = self.run_ops("upload", "--dir", str(folder), "--plan", str(plan_file))
		obj, upload_id, size = pending["database"]
		self.storage.complete(obj, upload_id, out["etags"]["database"])
		dl = {
			"site": SITE,
			"timeout": 20,
			"downloads": [
				{
					"component": "database",
					"url": self.storage.presign_get(obj, "d.gz"),
					"size": size,
					"sha256": "0" * 64,
				}
			],
		}
		(self.root / "dl.json").write_text(json.dumps(dl))
		code, _ = self.run_ops("fetch", "--dir", str(self.root / "r"), "--plan", str(self.root / "dl.json"))
		self.assertEqual(code, 1)
		self.assertFalse((self.root / "r" / "database.sql.gz").exists())
		self.assertFalse((self.root / "r" / "database.sql.gz.part").exists())

	def test_failed_upload_is_not_registered_and_can_be_aborted(self):
		folder = self.make_files()
		pending, plan_file = self.upload_all(folder)
		plan = json.loads(plan_file.read_text())
		for spec_ in plan["components"].values():
			for part in spec_["parts"]:  # point at an upload that does not exist
				part["url"] = part["url"].replace("uploadId=", "uploadId=gone")
		plan_file.write_text(json.dumps(plan))
		code, out = self.run_ops("upload", "--dir", str(folder), "--plan", str(plan_file))
		self.assertEqual(code, 1)
		self.assertFalse(out["ok"])
		self.assertNotIn("Signature", out["error"])  # no signed URL in the error
		self.assertNotIn("http", out["error"])
		obj, upload_id, size = pending["database"]
		self.assertFalse(self.storage.verify_object(obj, size))  # nothing was registered
		self.storage.abort(obj, upload_id)
		listed = self.raw.list_multipart_uploads(Bucket=self.bucket).get("Uploads", [])
		self.assertNotIn(upload_id, [u["UploadId"] for u in listed])

	def test_upload_of_a_changed_file_is_refused(self):
		folder = self.make_files()
		_, plan_file = self.upload_all(folder)
		(folder / "database.sql.gz").write_bytes(b"db" * 5_000_000)  # grew after the plan was made
		code, out = self.run_ops("upload", "--dir", str(folder), "--plan", str(plan_file))
		self.assertEqual(code, 1)
		self.assertIn("longer", out["error"])

	def test_stale_multipart_uploads_are_aborted(self):
		import datetime

		now = datetime.datetime.now(datetime.timezone.utc)
		aborted = []

		class Fake:
			def get_paginator(self, name):
				class P:
					def paginate(_, **kw):
						yield {
							"Uploads": [
								{
									"Key": "backups/a",
									"UploadId": "old",
									"Initiated": now - datetime.timedelta(hours=30),
								},
								{
									"Key": "backups/b",
									"UploadId": "new",
									"Initiated": now - datetime.timedelta(hours=1),
								},
							]
						}

				return P()

			def abort_multipart_upload(self, Bucket, Key, UploadId):
				aborted.append(UploadId)

		storage = s3.Storage(self.config, client=Fake())
		self.assertEqual(storage.abort_stale_uploads(24), 1)
		self.assertEqual(aborted, ["old"])  # the young upload is left alone

	def test_delete_removes_the_object(self):
		folder = self.make_files()
		pending, plan_file = self.upload_all(folder)
		out = self.run_ops("upload", "--dir", str(folder), "--plan", str(plan_file))[1]
		obj, upload_id, size = pending["private"]
		self.storage.complete(obj, upload_id, out["etags"]["private"])
		self.storage.delete(obj)
		self.assertFalse(self.storage.verify_object(obj, size))

	def test_connection_test(self):
		info = self.storage.test_connection()
		self.assertEqual(info["bucket"], self.bucket)
		bad = s3.Storage(s3.S3Config(**{**self.config.__dict__, "bucket": "does-not-exist-bucket"}))
		with self.assertRaises(s3.StorageError):
			bad.test_connection()


class ChecksumTests(unittest.TestCase):
	def test_checksums_are_only_sent_when_required(self):
		"""Hetzner and other S3-compatible stores reject the default checksum headers."""
		config = cfg(
			provider="Hetzner Object Storage",
			endpoint_url="https://fsn1.your-objectstorage.com",
			region="fsn1",
		)
		conf = s3.Storage(config).client.meta.config
		self.assertEqual(conf.request_checksum_calculation, "when_required")
		self.assertEqual(conf.response_checksum_validation, "when_required")

	def test_create_multipart_upload_sends_no_checksum_headers(self):
		sent = {}
		config = cfg(
			provider="Hetzner Object Storage",
			endpoint_url="https://fsn1.your-objectstorage.com",
			region="fsn1",
		)
		client = s3.Storage(config).client

		def capture(request, **_):
			sent.update({k.lower(): v for k, v in request.headers.items()})
			raise RuntimeError("stop")

		client.meta.events.register("before-send.s3.CreateMultipartUpload", capture)
		with self.assertRaises(Exception):
			client.create_multipart_upload(Bucket="backups-bucket", Key="k")
		self.assertNotIn("x-amz-checksum-algorithm", sent)
		self.assertNotIn("x-amz-sdk-checksum-algorithm", sent)
