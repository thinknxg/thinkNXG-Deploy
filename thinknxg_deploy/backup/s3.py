"""S3-compatible object storage for offsite backups (AWS S3, Hetzner, others).

The control plane (create / presign / complete / verify / delete) runs here on
the Deploy manager with the stored credentials. The data plane (moving the
bytes) runs on the hosting server through signed part URLs, so the secret key
never leaves the manager. Nothing in this module touches Frappe, so it can be
tested with a mocked S3.
"""

import math
import re
from dataclasses import dataclass

MIN_PART = 5 * 1024 * 1024
MAX_PARTS = 10000
# Keep the signed-URL list small for very large files.
TARGET_PARTS = 2000


class StorageError(Exception):
	"""A storage problem with a message that is safe to show and log."""


@dataclass
class S3Config:
	provider: str = "AWS S3"
	endpoint_url: str = ""
	region: str = ""
	bucket: str = ""
	access_key: str = ""
	secret_key: str = ""
	path_style: bool = False
	connect_timeout: int = 10
	read_timeout: int = 60
	part_size_mb: int = 16
	sse: str = ""
	kms_key_id: str = ""
	prefix: str = "backups"
	upload_link_minutes: int = 360
	download_link_minutes: int = 15

	def validate(self):
		missing = [n for n in ("bucket", "access_key", "secret_key") if not getattr(self, n)]
		if self.provider != "AWS S3" and not self.endpoint_url:
			missing.append("endpoint_url")
		if missing:
			raise StorageError("Storage settings are incomplete: " + ", ".join(missing))
		# Plain http is accepted for a local test server only.
		if self.endpoint_url and not re.match(
			r"^(https://|http://(localhost|127\.0\.0\.1)(:\d+)?(/|$))", self.endpoint_url
		):
			raise StorageError("The endpoint URL must start with https://")
		if self.part_size_mb < 5:
			raise StorageError("The multipart part size must be at least 5 MB")


def safe_segment(value: str) -> str:
	return re.sub(r"[^A-Za-z0-9._-]", "_", value or "") or "_"


def object_key(prefix: str, site: str, backup_id: str, filename: str) -> str:
	"""backups/<site>/<yyyy>/<mm>/<yyyy-mm-dd_hhmmss>/<file>"""
	m = re.match(r"^(\d{4})-(\d{2})-\d{2}_\d{6}$", backup_id)
	if not m:
		raise StorageError("Invalid backup id")
	parts = [p for p in (prefix or "").strip("/").split("/") if p]
	parts += [safe_segment(site), m.group(1), m.group(2), backup_id, filename]
	return "/".join(parts)


def plan_parts(size: int, part_size: int) -> tuple[int, int]:
	"""Return (part_size, part_count) for a file, within the S3 limits."""
	part_size = max(int(part_size), MIN_PART)
	if size > part_size * TARGET_PARTS:
		part_size = math.ceil(size / TARGET_PARTS)
	if size > part_size * MAX_PARTS:  # cannot happen with TARGET_PARTS, kept as a guard
		raise StorageError("The file is too large for a multipart upload")
	return part_size, max(1, math.ceil(size / part_size))


def lifecycle_policy(prefix: str, noncurrent_days: int, abort_days: int = 7) -> dict:
	"""Lifecycle rule that removes OLD VERSIONS only. Current objects are untouched."""
	if noncurrent_days < 1:
		raise StorageError("Noncurrent version retention must be at least 1 day")
	folder = (prefix or "").strip("/")
	return {
		"Rules": [
			{
				"ID": "thinknxg-expire-noncurrent-backup-versions",
				"Status": "Enabled",
				"Filter": {"Prefix": folder + "/" if folder else ""},
				"NoncurrentVersionExpiration": {"NoncurrentDays": int(noncurrent_days)},
				"AbortIncompleteMultipartUpload": {"DaysAfterInitiation": int(abort_days)},
			}
		]
	}


class Storage:
	def __init__(self, config: S3Config, client=None):
		config.validate()
		self.cfg = config
		self._client = client

	@property
	def client(self):
		if self._client is None:
			import boto3
			from botocore.config import Config

			options = {
				"signature_version": "s3v4",
				"s3": {"addressing_style": self._addressing()},
				"connect_timeout": self.cfg.connect_timeout,
				"read_timeout": self.cfg.read_timeout,
				"retries": {"max_attempts": 5, "mode": "standard"},
			}
			try:
				# Recent botocore adds checksum headers to every upload by default. AWS accepts
				# them; Hetzner and most other S3-compatible stores answer InvalidArgument
				# (and the server-side PUT of a presigned part could not satisfy them anyway).
				config = Config(
					**options,
					request_checksum_calculation="when_required",
					response_checksum_validation="when_required",
				)
			except TypeError:  # older botocore does not add them
				config = Config(**options)
			self._client = boto3.client(
				"s3",
				endpoint_url=self.cfg.endpoint_url or None,
				region_name=self.cfg.region or None,
				aws_access_key_id=self.cfg.access_key,
				aws_secret_access_key=self.cfg.secret_key,
				config=config,
			)
		return self._client

	# -- helpers ------------------------------------------------------
	def _addressing(self) -> str:
		if self.cfg.path_style:
			return "path"
		# AWS and Hetzner both serve virtual-hosted style (bucket.host).
		return "virtual" if self.cfg.provider in ("AWS S3", "Hetzner Object Storage") else "auto"

	def _wrap(self, exc: Exception) -> StorageError:
		text = str(exc)
		for secret in (self.cfg.secret_key, self.cfg.access_key):
			if secret:
				text = text.replace(secret, "***")
		return StorageError(text[:400])

	def _sse_args(self) -> dict:
		if self.cfg.sse == "AES256":
			return {"ServerSideEncryption": "AES256"}
		if self.cfg.sse == "aws:kms":
			args = {"ServerSideEncryption": "aws:kms"}
			if self.cfg.kms_key_id:
				args["SSEKMSKeyId"] = self.cfg.kms_key_id
			return args
		return {}

	# -- operations ---------------------------------------------------
	def start_upload(self, key: str, sha256: str = "") -> str:
		try:
			args = {
				"Bucket": self.cfg.bucket,
				"Key": key,
				"ContentType": "application/gzip",
				**self._sse_args(),
			}
			if sha256:
				args["Metadata"] = {"sha256": sha256}
			return self.client.create_multipart_upload(**args)["UploadId"]
		except Exception as exc:
			raise self._wrap(exc) from None

	def presign_parts(self, key: str, upload_id: str, count: int) -> list[dict]:
		try:
			return [
				{
					"n": n,
					"url": self.client.generate_presigned_url(
						"upload_part",
						Params={
							"Bucket": self.cfg.bucket,
							"Key": key,
							"UploadId": upload_id,
							"PartNumber": n,
						},
						ExpiresIn=self.cfg.upload_link_minutes * 60,
					),
				}
				for n in range(1, count + 1)
			]
		except Exception as exc:
			raise self._wrap(exc) from None

	def complete(self, key: str, upload_id: str, parts: list[dict]):
		try:
			self.client.complete_multipart_upload(
				Bucket=self.cfg.bucket, Key=key, UploadId=upload_id, MultipartUpload={"Parts": parts}
			)
		except Exception as exc:
			raise self._wrap(exc) from None

	def abort(self, key: str, upload_id: str):
		try:
			self.client.abort_multipart_upload(Bucket=self.cfg.bucket, Key=key, UploadId=upload_id)
		except Exception:
			pass

	def verify_object(self, key: str, size: int) -> bool:
		"""True only when the object exists with exactly the expected size."""
		try:
			head = self.client.head_object(Bucket=self.cfg.bucket, Key=key)
		except Exception:
			return False
		return int(head.get("ContentLength", -1)) == int(size)

	def presign_get(self, key: str, filename: str) -> str:
		try:
			return self.client.generate_presigned_url(
				"get_object",
				Params={
					"Bucket": self.cfg.bucket,
					"Key": key,
					"ResponseContentDisposition": 'attachment; filename="%s"' % safe_segment(filename),
				},
				ExpiresIn=self.cfg.download_link_minutes * 60,
			)
		except Exception as exc:
			raise self._wrap(exc) from None

	def delete(self, key: str):
		try:
			self.client.delete_object(Bucket=self.cfg.bucket, Key=key)
		except Exception as exc:
			raise self._wrap(exc) from None

	def abort_stale_uploads(self, older_than_hours: int = 24) -> int:
		"""Abort multipart uploads left behind under the backup prefix."""
		import datetime

		cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=older_than_hours)
		prefix = (self.cfg.prefix or "").strip("/")
		aborted = 0
		try:
			paginator = self.client.get_paginator("list_multipart_uploads")
			for page in paginator.paginate(Bucket=self.cfg.bucket, Prefix=prefix + "/" if prefix else ""):
				for up in page.get("Uploads", []):
					if up["Initiated"] < cutoff:
						self.abort(up["Key"], up["UploadId"])
						aborted += 1
		except Exception as exc:
			raise self._wrap(exc) from None
		return aborted

	def test_connection(self) -> dict:
		result = {"bucket": self.cfg.bucket, "versioning": "unknown"}
		try:
			self.client.head_bucket(Bucket=self.cfg.bucket)
			self.client.list_objects_v2(Bucket=self.cfg.bucket, MaxKeys=1)
		except Exception as exc:
			raise self._wrap(exc) from None
		try:
			result["versioning"] = self.client.get_bucket_versioning(Bucket=self.cfg.bucket).get(
				"Status", "Disabled"
			)
		except Exception:
			pass
		return result
