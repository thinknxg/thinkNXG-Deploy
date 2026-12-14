# Copyright (c) 2026, thinkNXG Technologies and Contributors
# See license.txt

"""Backup orchestration: scheduling, retries, retention, offsite, downloads, restore.

The hosting server and the object store are replaced by fakes, so this runs on a
bench without Docker or S3 (the real pipeline is covered by test_backup_s3.py
and was run end to end against a Docker site).
"""

import json
from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, now_datetime
from frappe.utils.synchronization import filelock

from thinknxg_deploy.backup import api, permissions, restore, service
from thinknxg_deploy.backup.s3 import StorageError

SECRET = "s3-secret-key-for-tests-0123"


def result_with(payload: dict) -> dict:
	"""Shape of a run_playbook result carrying one THINKNXG_BACKUP_OPS marker."""
	msg = "THINKNXG_BACKUP_OPS " + json.dumps(payload)
	return {"data": {"raw_json": {"plays": [{"tasks": [{"hosts": {"h": {"msg": msg}}}]}]}}}


def comps(db=1000, pub=200, priv=300):
	out = {"database": {"file": "database.sql.gz", "size": db, "sha256": "d" * 64}}
	if pub is not None:
		out["public"] = {"file": "public-files.tar.gz", "size": pub, "sha256": "e" * 64}
	if priv is not None:
		out["private"] = {"file": "private-files.tar.gz", "size": priv, "sha256": "f" * 64}
	return out


class FakeHost:
	"""Stands in for backup_ops.yml on the hosting server."""

	def __init__(self):
		self.calls = []
		self.fail_for = set()  # site urls whose create fails
		self.fail_actions = set()

	def __call__(self, site_doc, extra, timeout=3600):
		self.calls.append((site_doc.site_url, extra["action"], dict(extra)))
		if extra["action"] in self.fail_actions or (
			extra["action"] == "create" and site_doc.site_url in self.fail_for
		):
			raise Exception(f"{extra['action']} failed for {site_doc.site_url}")
		if extra["action"] == "create":
			root = "onsite" if extra["target"] == "onsite" else "offsite-staging"
			return result_with(
				{
					"ok": True,
					"id": extra["backup_id"],
					"dir": f"/home/{site_doc.bench_name}/backups/{root}/{extra['backup_id']}",
					"verified": bool(extra.get("verify_backup")),
					"components": comps(),
				}
			)
		if extra["action"] == "upload":
			parts = {k: [{"PartNumber": 1, "ETag": "etag"}] for k in extra["plan_json"]["components"]}
			return result_with({"ok": True, "etags": parts, "seconds": 1})
		return result_with({"ok": True})

	def actions(self, name=None):
		return [c[1] for c in self.calls if name is None or c[0] == name]


class FakeStorage:
	def __init__(self):
		self.cfg = type(
			"C",
			(),
			{
				"provider": "Hetzner Object Storage",
				"bucket": "bk-test",
				"download_link_minutes": 15,
				"prefix": "backups",
				"part_size_mb": 16,
			},
		)()
		self.started, self.aborted, self.completed, self.deleted = [], [], [], []
		self.verify_ok = True

	def start_upload(self, key, sha=""):
		self.started.append(key)
		return "upload-" + str(len(self.started))

	def presign_parts(self, key, upload_id, count):
		return [
			{"n": n, "url": f"https://signed.example/{key}?n={n}&X-Amz-Signature=zzz"}
			for n in range(1, count + 1)
		]

	def complete(self, key, upload_id, parts):
		self.completed.append(key)

	def verify_object(self, key, size):
		return self.verify_ok

	def abort(self, key, upload_id):
		self.aborted.append(key)

	def presign_get(self, key, filename):
		return f"https://signed.example/get/{key}?X-Amz-Expires=900"

	def delete(self, key):
		self.deleted.append(key)


class BackupTestBase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.created_sites = []
		cls.real_sites = frappe.get_all("thinkNXG Site", filters={"status": "Deployed"}, pluck="name")
		for name in cls.real_sites:  # keep the scheduler away from real records
			frappe.db.set_value("thinkNXG Site", name, "status", "Stopped")
		frappe.db.commit()
		cls.addClassCleanup(cls._restore_real_sites)

	@classmethod
	def _restore_real_sites(cls):
		for name in cls.real_sites:
			frappe.db.set_value("thinkNXG Site", name, "status", "Deployed")
		frappe.db.commit()

	def setUp(self):
		frappe.set_user("Administrator")
		self.host = FakeHost()
		self.storage = FakeStorage()
		p = patch.object(service, "_ops", self.host)
		p.start()
		self.addCleanup(p.stop)
		p = patch.object(service, "get_storage", lambda settings=None: self.storage)
		p.start()
		self.addCleanup(p.stop)
		p = patch.object(service, "enqueue_run", lambda name: service.run_backup(name))
		p.start()
		self.addCleanup(p.stop)
		self.settings = frappe.get_single("Backup Settings")
		self.set_settings(
			enabled=1,
			onsite_enabled=1,
			offsite_enabled=0,
			onsite_interval_hours=24,
			offsite_interval_hours=24,
			onsite_retention=3,
			retry_attempts=2,
			retry_backoff_minutes=10,
			verify_after_backup=1,
		)
		self.addCleanup(self.cleanup)

	def set_settings(self, **kw):
		s = frappe.get_single("Backup Settings")
		for k, v in kw.items():
			s.set(k, v)
		s.flags.ignore_validate = True
		s.save(ignore_permissions=True)
		frappe.db.commit()

	def make_site(self, tag: str, status: str = "Deployed") -> str:
		server = frappe.get_all("Server", pluck="name", limit=1)[0]
		doc = frappe.get_doc(
			{
				"doctype": "thinkNXG Site",
				"bench_name": f"bkt{tag}",
				"site_url": f"bkt{tag}.example.test",
				"server_name": server,
				"status": status,
			}
		)
		doc.name = f"BKT-{tag}"
		self._purge(doc.name)  # leftovers of an aborted earlier run
		doc.db_insert()
		frappe.db.set_value("thinkNXG Site", doc.name, "docstatus", 1)
		frappe.db.commit()
		self.created_sites.append(doc.name)
		return doc.name

	@staticmethod
	def _purge(site):
		for dt in ("Restore Run", "Site Backup"):
			frappe.db.delete(dt, {"site": site})
		frappe.db.delete("Backup Audit Log", {"site": site})
		frappe.db.delete("thinkNXG Site", {"name": site})

	def cleanup(self):
		frappe.set_user("Administrator")
		for site in self.created_sites:
			self._purge(site)
		self.created_sites.clear()
		frappe.db.commit()

	def backup(self, site, backup_type="Onsite", trigger="Manual"):
		name = service.create_record(site, backup_type, trigger, enqueue=False)
		service.run_backup(name)
		return frappe.get_doc("Site Backup", name)

	def completed(self, site, n, hours_apart=24, in_use=0, backup_type="Onsite"):
		"""Insert n completed backups of one type, oldest first."""
		names = []
		for i in range(n):
			stamp = now_datetime() - timedelta(hours=hours_apart * (n - i))
			doc = frappe.get_doc(
				{
					"doctype": "Site Backup",
					"site": site,
					"site_url": frappe.db.get_value("thinkNXG Site", site, "site_url"),
					"bench_name": frappe.db.get_value("thinkNXG Site", site, "bench_name"),
					"backup_type": backup_type,
					"status": "Completed",
					"trigger": "Scheduled",
					"backup_id": f"2026-01-{i + 1:02d}_020000",
					"db_key": f"backups/x/2026/01/{i + 1:02d}/database.sql.gz",
					"public_key": f"backups/x/2026/01/{i + 1:02d}/public-files.tar.gz",
					"private_key": f"backups/x/2026/01/{i + 1:02d}/private-files.tar.gz",
					"db_status": "Completed",
					"public_status": "Completed",
					"private_status": "Completed",
					"completed_at": stamp,
					"storage_path": f"/home/x/backups/onsite/2026-01-{i + 1:02d}_020000",
				}
			).insert(ignore_permissions=True)
			names.append(doc.name)
		frappe.db.commit()
		return names


class TestOnsiteBackup(BackupTestBase):
	def test_onsite_backup_records_every_component(self):
		site = self.make_site("a1")
		doc = self.backup(site)
		self.assertEqual(doc.status, "Completed")
		self.assertEqual((doc.db_status, doc.public_status, doc.private_status), ("Completed",) * 3)
		self.assertEqual(doc.total_size, 1500)
		self.assertEqual(doc.verification_status, "Verified")
		self.assertTrue(doc.storage_path.endswith(f"/backups/onsite/{doc.backup_id}"))
		self.assertTrue(doc.db_key.endswith("database.sql.gz"))
		self.assertEqual(doc.attempts, 1)
		create = next(c for c in self.host.calls if c[1] == "create")[2]
		self.assertEqual((create["target"], create["verify_backup"]), ("onsite", 1))
		self.assertFalse(frappe.db.exists("Backup Audit Log", {"action": "Backup Failed", "site": site}))
		self.assertTrue(
			frappe.db.exists("Backup Audit Log", {"action": "Backup Created", "backup": doc.name})
		)

	def test_verification_can_be_switched_off(self):
		site = self.make_site("a2")
		self.set_settings(verify_after_backup=0)
		doc = self.backup(site)
		self.assertEqual(doc.verification_status, "Not Verified")

	def test_a_backup_without_a_database_is_a_failure(self):
		site = self.make_site("a3")
		orig = self.host.__call__

		def no_db(site_doc, extra, timeout=3600):
			if extra["action"] == "create":
				return result_with({"ok": True, "dir": "/x", "components": {"public": comps()["public"]}})
			return orig(site_doc, extra, timeout)

		with patch.object(service, "_ops", no_db):
			doc = self.backup(site)
		self.assertEqual(doc.status, "Failed")

	def test_only_deployed_sites_can_be_backed_up(self):
		site = self.make_site("a4", status="Stopped")
		with self.assertRaises(frappe.ValidationError):
			service.create_record(site, "Onsite", "Manual", enqueue=False)

	def test_overlapping_backups_of_one_site_and_type_are_prevented(self):
		site = self.make_site("a5")
		service.create_record(site, "Onsite", "Manual", enqueue=False)
		with self.assertRaises(frappe.ValidationError):
			service.create_record(site, "Onsite", "Manual", enqueue=False)
		# the other backup type is independent
		service.create_record(site, "Offsite", "Manual", enqueue=False)

	def test_running_job_is_blocked_by_the_site_lock(self):
		site = self.make_site("a6")
		name = service.create_record(site, "Onsite", "Manual", enqueue=False)
		with filelock(f"thinknxg_backup_{frappe.scrub(site)}_onsite", timeout=0):
			service.run_backup(name)
		doc = frappe.get_doc("Site Backup", name)
		self.assertEqual(doc.status, "Failed")
		self.assertIn("already running", doc.error)
		self.assertIsNone(doc.next_retry_at)
		self.assertNotIn("create", self.host.actions())

	def test_finished_backup_is_not_run_twice(self):
		site = self.make_site("a7")
		doc = self.backup(site)
		service.run_backup(doc.name)
		self.assertEqual(self.host.actions().count("create"), 1)

	def test_second_backup_gets_a_different_id(self):
		site = self.make_site("a8")
		first = self.backup(site)
		second = self.backup(site)
		self.assertNotEqual(first.backup_id, second.backup_id)


class TestScheduler(BackupTestBase):
	def test_every_deployed_site_is_backed_up_and_one_failure_does_not_stop_the_others(self):
		a, b, c = self.make_site("s1"), self.make_site("s2"), self.make_site("s3")
		self.host.fail_for.add("bkts2.example.test")
		service.tick()
		status = {s: frappe.db.get_value("Site Backup", {"site": s}, "status") for s in (a, b, c)}
		self.assertEqual(status, {a: "Completed", b: "Failed", c: "Completed"})
		failed = frappe.get_doc("Site Backup", {"site": b})
		self.assertIsNotNone(failed.next_retry_at)
		self.assertIn("failed for bkts2", failed.error)

	def test_a_second_tick_does_not_create_duplicates(self):
		a = self.make_site("d1")
		service.tick()
		service.tick()
		self.assertEqual(frappe.db.count("Site Backup", {"site": a}), 1)

	def test_stopped_sites_are_skipped(self):
		a = self.make_site("d2", status="Stopped")
		service.tick()
		self.assertEqual(frappe.db.count("Site Backup", {"site": a}), 0)

	def test_disabled_automation_does_nothing(self):
		a = self.make_site("d3")
		self.set_settings(enabled=0)
		service.tick()
		self.assertEqual(frappe.db.count("Site Backup", {"site": a}), 0)

	def test_onsite_and_offsite_are_scheduled_independently(self):
		a = self.make_site("d4")
		self.set_settings(offsite_enabled=0)
		service.tick()
		self.assertEqual(frappe.db.count("Site Backup", {"site": a, "backup_type": "Offsite"}), 0)
		self.set_settings(offsite_enabled=1, bucket="b-test", access_key="AK")
		service.tick()
		self.assertEqual(frappe.db.count("Site Backup", {"site": a, "backup_type": "Offsite"}), 1)
		self.assertEqual(frappe.db.count("Site Backup", {"site": a, "backup_type": "Onsite"}), 1)

	def test_frequency_is_configurable(self):
		a = self.make_site("d5")
		doc = self.backup(a)
		frappe.db.set_value("Site Backup", doc.name, "completed_at", add_to_date(now_datetime(), hours=-3))
		self.set_settings(onsite_interval_hours=6)
		service.tick()
		self.assertEqual(frappe.db.count("Site Backup", {"site": a}), 1)  # not due yet
		self.set_settings(onsite_interval_hours=2)
		service.tick()
		self.assertEqual(frappe.db.count("Site Backup", {"site": a}), 2)

	def test_missed_runs_are_made_up_once(self):
		a = self.make_site("d6")
		doc = self.backup(a)
		frappe.db.set_value("Site Backup", doc.name, "completed_at", add_to_date(now_datetime(), days=-5))
		service.tick()
		service.tick()
		self.assertEqual(frappe.db.count("Site Backup", {"site": a}), 2)

	def test_failed_run_is_retried_with_backoff_and_then_given_up(self):
		a = self.make_site("r1")
		self.host.fail_for.add("bktr1.example.test")
		doc = self.backup(a, trigger="Scheduled")
		self.assertEqual(doc.status, "Failed")
		first_retry = doc.next_retry_at
		self.assertGreater(first_retry, now_datetime() + timedelta(minutes=8))
		# not yet due
		service.process_retries()
		self.assertEqual(frappe.db.get_value("Site Backup", doc.name, "attempts"), 1)
		# due: second attempt (still failing), longer delay
		frappe.db.set_value("Site Backup", doc.name, "next_retry_at", add_to_date(now_datetime(), minutes=-1))
		service.process_retries()
		doc.reload()
		self.assertEqual((doc.attempts, doc.status), (2, "Failed"))
		self.assertGreater(doc.next_retry_at, first_retry + timedelta(minutes=5))
		# third attempt is the last allowed (retry_attempts=2)
		frappe.db.set_value("Site Backup", doc.name, "next_retry_at", add_to_date(now_datetime(), minutes=-1))
		service.process_retries()
		doc.reload()
		self.assertEqual(doc.attempts, 3)
		self.assertIsNone(doc.next_retry_at)
		# the failure that exhausted its retries holds the next run back for a full interval
		service.tick()
		self.assertEqual(frappe.db.count("Site Backup", {"site": a}), 1)

	def test_retry_succeeds_after_a_transient_failure(self):
		a = self.make_site("r2")
		self.host.fail_for.add("bktr2.example.test")
		doc = self.backup(a, trigger="Scheduled")
		self.host.fail_for.clear()
		frappe.db.set_value("Site Backup", doc.name, "next_retry_at", add_to_date(now_datetime(), minutes=-1))
		service.process_retries()
		doc.reload()
		self.assertEqual((doc.status, doc.attempts), ("Completed", 2))

	def test_manual_failures_are_not_retried(self):
		a = self.make_site("r3")
		self.host.fail_for.add("bktr3.example.test")
		doc = self.backup(a, trigger="Manual")
		self.assertIsNone(doc.next_retry_at)

	def test_interrupted_runs_are_detected_and_retried(self):
		a = self.make_site("i1")
		name = service.create_record(a, "Onsite", "Scheduled", enqueue=False)
		frappe.db.set_value(
			"Site Backup",
			name,
			{"status": "Running", "started_at": add_to_date(now_datetime(), hours=-9), "attempts": 1},
		)
		service.mark_interrupted()
		doc = frappe.get_doc("Site Backup", name)
		self.assertEqual(doc.status, "Interrupted")
		self.assertIsNotNone(doc.next_retry_at)
		# a run that is only a few minutes old is left alone
		other = self.make_site("i2")
		n2 = service.create_record(other, "Onsite", "Scheduled", enqueue=False)
		frappe.db.set_value("Site Backup", n2, {"status": "Running", "started_at": now_datetime()})
		service.mark_interrupted()
		self.assertEqual(frappe.db.get_value("Site Backup", n2, "status"), "Running")

	def test_monitoring_data(self):
		a = self.make_site("m1")
		self.backup(a)
		info = service.schedule_for(a)
		self.assertIsNotNone(info["onsite"]["last_success"])
		self.assertEqual(info["onsite"]["last_size"], 1500)
		self.assertGreater(info["onsite"]["next_due"], now_datetime())
		self.assertEqual(info["onsite"]["failed_7d"], 0)
		self.assertFalse(info["offsite"]["enabled"])


class TestRetention(BackupTestBase):
	def test_only_the_oldest_beyond_the_limit_are_deleted_per_site(self):
		a, b = self.make_site("t1"), self.make_site("t2")
		names_a = self.completed(a, 6)
		self.completed(b, 2)
		removed = service.apply_retention(a)
		self.assertEqual(set(removed), set(names_a[:3]))  # limit 3 keeps the newest 3
		deletes = [c[2]["backup_id"] for c in self.host.calls if c[1] == "delete"]
		self.assertEqual(len(deletes), 3)
		self.assertEqual(frappe.db.count("Site Backup", {"site": a, "status": "Completed"}), 3)
		self.assertEqual(frappe.db.count("Site Backup", {"site": b, "status": "Completed"}), 2)
		self.assertTrue(
			all(
				c[0] == frappe.db.get_value("thinkNXG Site", a, "site_url")
				for c in self.host.calls
				if c[1] == "delete"
			)
		)
		for n in names_a[:3]:
			self.assertEqual(frappe.db.get_value("Site Backup", n, "status"), "Deleted")

	def test_latest_successful_backup_is_never_deleted(self):
		a = self.make_site("t3")
		names = self.completed(a, 3)
		self.set_settings(onsite_retention=1)
		service.apply_retention(a)
		self.assertEqual(frappe.db.get_value("Site Backup", names[-1], "status"), "Completed")
		self.assertEqual(frappe.db.count("Site Backup", {"site": a, "status": "Completed"}), 1)

	def test_backup_being_restored_is_kept(self):
		a = self.make_site("t4")
		names = self.completed(a, 5)
		frappe.db.set_value("Site Backup", names[0], "in_use", 1)
		removed = service.apply_retention(a)
		self.assertNotIn(names[0], removed)
		self.assertEqual(frappe.db.get_value("Site Backup", names[0], "status"), "Completed")

	def test_failed_backups_do_not_count_and_are_not_deleted(self):
		a = self.make_site("t5")
		self.host.fail_for.add("bktt5.example.test")
		failed = self.backup(a)
		self.host.fail_for.clear()
		self.completed(a, 3)
		self.assertEqual(service.apply_retention(a), [])
		self.assertEqual(frappe.db.get_value("Site Backup", failed.name, "status"), "Failed")

	def test_a_cleanup_error_keeps_the_record_and_the_backup(self):
		a = self.make_site("t6")
		self.completed(a, 5)
		self.host.fail_actions.add("delete")
		self.assertEqual(service.apply_retention(a), [])
		self.assertEqual(frappe.db.count("Site Backup", {"site": a, "status": "Completed"}), 5)

	def test_retention_runs_after_a_successful_backup(self):
		a = self.make_site("t7")
		self.completed(a, 4)
		self.backup(a)  # 5th completed; limit 3
		self.assertEqual(frappe.db.count("Site Backup", {"site": a, "status": "Completed"}), 3)


class TestOffsiteRetention(BackupTestBase):
	def setUp(self):
		super().setUp()
		self.set_settings(
			offsite_enabled=1, bucket="bk-test", access_key="AK", offsite_retention=2, onsite_retention=5
		)

	def test_oldest_offsite_backups_are_deleted_from_the_bucket(self):
		a = self.make_site("fr1")
		names = self.completed(a, 4, backup_type="Offsite")
		onsite = self.completed(a, 3)
		removed = service.apply_retention(a, backup_type="Offsite")
		self.assertEqual(set(removed), set(names[:2]))
		self.assertEqual(len(self.storage.deleted), 6)  # three objects per backup
		self.assertTrue(all("/01/" in k or "/02/" in k for k in self.storage.deleted))
		for n in names[:2]:
			self.assertEqual(frappe.db.get_value("Site Backup", n, "status"), "Deleted")
		for n in names[2:] + onsite:
			self.assertEqual(frappe.db.get_value("Site Backup", n, "status"), "Completed")
		self.assertEqual(self.host.actions(), [])  # nothing on the server was touched

	def test_a_storage_error_keeps_the_record(self):
		a = self.make_site("fr2")
		names = self.completed(a, 3, backup_type="Offsite")

		def boom(key):
			raise StorageError("down")

		self.storage.delete = boom
		self.assertEqual(service.apply_retention(a, backup_type="Offsite"), [])
		self.assertEqual(frappe.db.get_value("Site Backup", names[0], "status"), "Completed")

	def test_offsite_backup_in_use_and_the_latest_are_kept(self):
		a = self.make_site("fr3")
		names = self.completed(a, 4, backup_type="Offsite")
		frappe.db.set_value("Site Backup", names[0], "in_use", 1)
		self.set_settings(offsite_retention=1)
		removed = service.apply_retention(a, backup_type="Offsite")
		self.assertNotIn(names[0], removed)
		self.assertNotIn(names[-1], removed)

	def test_retention_runs_after_a_successful_offsite_backup(self):
		a = self.make_site("fr4")
		self.completed(a, 3, backup_type="Offsite")
		self.backup(a, "Offsite")
		self.assertEqual(
			frappe.db.count("Site Backup", {"site": a, "backup_type": "Offsite", "status": "Completed"}), 2
		)


class TestOffsiteBackup(BackupTestBase):
	def setUp(self):
		super().setUp()
		self.set_settings(
			offsite_enabled=1,
			bucket="bk-test",
			access_key="AKIATEST",
			storage_provider="Hetzner Object Storage",
		)

	def test_offsite_backup_uploads_verifies_and_records_locations(self):
		a = self.make_site("o1")
		doc = self.backup(a, "Offsite")
		self.assertEqual(doc.status, "Completed")
		self.assertEqual(doc.verification_status, "Verified")
		self.assertEqual((doc.storage_provider, doc.bucket), ("Hetzner Object Storage", "bk-test"))
		year, month = doc.backup_id[:4], doc.backup_id[5:7]
		self.assertEqual(
			doc.db_key, f"backups/bkto1.example.test/{year}/{month}/{doc.backup_id}/database.sql.gz"
		)
		self.assertTrue(doc.public_key.endswith("public-files.tar.gz"))
		self.assertEqual(len(self.storage.completed), 3)
		self.assertEqual(self.storage.aborted, [])
		self.assertGreaterEqual(doc.upload_seconds, 0)
		# the temporary staging copy on the server is removed
		self.assertEqual(self.host.actions()[-1], "delete")
		self.assertEqual([c[2]["target"] for c in self.host.calls if c[1] == "delete"], ["offsite"])

	def test_signed_urls_and_secrets_never_reach_the_record(self):
		a = self.make_site("o2")
		doc = self.backup(a, "Offsite")
		blob = json.dumps(doc.as_dict(), default=str)
		self.assertNotIn("X-Amz-Signature", blob)
		self.assertNotIn("signed.example", blob)
		up = next(c for c in self.host.calls if c[1] == "upload")[2]
		self.assertNotIn("secret", json.dumps(up).lower())  # no storage credential goes to the server

	def test_failed_upload_is_not_registered_and_is_cleaned_up(self):
		a = self.make_site("o3")
		self.host.fail_actions.add("upload")
		doc = self.backup(a, "Offsite")
		self.assertEqual(doc.status, "Failed")
		self.assertFalse(doc.db_key)
		self.assertEqual(self.storage.completed, [])
		self.assertEqual(len(self.storage.aborted), 3)  # incomplete multipart uploads aborted
		self.assertIn("delete", self.host.actions())  # staging removed

	def test_object_with_wrong_size_fails_verification(self):
		a = self.make_site("o4")
		self.storage.verify_ok = False
		with patch.object(service, "_retry", lambda fn, attempts=3: fn()):
			doc = self.backup(a, "Offsite")
		self.assertEqual(doc.status, "Failed")
		self.assertIn("Verification failed", doc.error)
		self.assertNotEqual(doc.verification_status, "Verified")

	def test_transient_storage_error_is_retried(self):
		a = self.make_site("o5")
		attempts = {"n": 0}
		real = self.storage.complete

		def flaky(key, upload_id, parts):
			attempts["n"] += 1
			if attempts["n"] == 1:
				raise StorageError("connection reset")
			real(key, upload_id, parts)

		self.storage.complete = flaky
		with patch("time.sleep"):
			doc = self.backup(a, "Offsite")
		self.assertEqual(doc.status, "Completed")

	def test_offsite_failure_does_not_touch_the_onsite_backup(self):
		a = self.make_site("o6")
		onsite = self.backup(a, "Onsite")
		self.host.fail_actions.add("upload")
		self.backup(a, "Offsite")
		self.assertEqual(frappe.db.get_value("Site Backup", onsite.name, "status"), "Completed")

	def test_offsite_disabled_until_configured(self):
		a = self.make_site("o7")
		self.set_settings(offsite_enabled=0)
		with self.assertRaises(frappe.ValidationError):
			api.start_backup(a, "Offsite")
		self.assertEqual(api.start_backup(a, "Onsite")["jobs"][0]["backup_type"], "Onsite")


class TestAccessDeleteAndDownload(BackupTestBase):
	def make_user(self, email, roles):
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": "Bk",
					"send_welcome_email": 0,
					"roles": [{"role": r} for r in roles],
				}
			).insert(ignore_permissions=True)
		return email

	def test_users_cannot_see_or_download_other_sites_backups(self):
		owner_site = self.make_site("u1")
		other_site = self.make_site("u2")
		frappe.db.set_value("thinkNXG Site", owner_site, "owner", "bkowner@example.com")
		self.make_user("bkowner@example.com", ["thinkNXG Deploy User"])
		self.set_settings(offsite_enabled=1, bucket="bk-test", access_key="AK")
		off_own = self.backup(owner_site, "Offsite")
		off_other = self.backup(other_site, "Offsite")
		frappe.set_user("bkowner@example.com")
		try:
			self.assertTrue(api.request_download(off_own.name, "database")["url"].startswith("https://"))
			with self.assertRaises(frappe.PermissionError):
				api.request_download(off_other.name, "database")
			with self.assertRaises(frappe.PermissionError):
				api.list_backups(other_site)
			with self.assertRaises(frappe.PermissionError):
				api.delete_backup(off_other.name)
			with self.assertRaises(frappe.PermissionError):
				api.restore_backup(off_other.name, 1, 0, 0, "x")
			self.assertEqual(len(api.list_backups(owner_site)), 1)
			visible = frappe.get_list("Site Backup", pluck="name")
			self.assertIn(off_own.name, visible)
			self.assertNotIn(off_other.name, visible)
			with self.assertRaises(frappe.PermissionError):
				api.storage_status()  # settings are for System Manager only
		finally:
			frappe.set_user("Administrator")

	def test_record_permissions_are_read_only_for_users(self):
		doc = frappe._dict(site="X")
		with (
			patch("frappe.has_permission", return_value=True),
			patch.object(permissions, "_is_manager", return_value=False),
		):
			self.assertTrue(permissions.site_backup_has_permission(doc, "read", "u@example.com"))
			self.assertFalse(permissions.site_backup_has_permission(doc, "write", "u@example.com"))
			self.assertFalse(permissions.site_backup_has_permission(doc, "delete", "u@example.com"))
		self.assertIn("`tabthinkNXG Site`", permissions.site_backup_conditions("someone@example.com") or "")
		self.assertEqual(permissions.site_backup_conditions("Administrator"), "")

	def test_offsite_download_uses_a_short_lived_signed_url_and_is_audited(self):
		a = self.make_site("u3")
		self.set_settings(offsite_enabled=1, bucket="bk-test", access_key="AK")
		doc = self.backup(a, "Offsite")
		out = api.request_download(doc.name, "private")
		self.assertEqual(out["mode"], "url")
		self.assertIn(doc.private_key, out["url"])
		self.assertEqual(out["expires_minutes"], 15)
		self.assertTrue(frappe.db.exists("Backup Audit Log", {"action": "Download Link", "backup": doc.name}))

	def test_onsite_download_is_staged_and_token_bound_to_the_user(self):
		a = self.make_site("u4")
		doc = self.backup(a)
		with patch("frappe.enqueue"):
			out = api.request_download(doc.name, "database")
		self.assertEqual(out["mode"], "staged")
		state = frappe.cache.get_value("thinknxg_backup_dl::" + out["token"])
		self.assertEqual((state["user"], state["status"]), ("Administrator", "Staging"))
		frappe.session.user = "other@example.com"
		try:
			with self.assertRaises(frappe.PermissionError):
				api.download_status(out["token"])
		finally:
			frappe.session.user = "Administrator"
		with self.assertRaises(frappe.DoesNotExistError):
			api.download_status("not-a-token")

	def test_cannot_download_a_missing_component_or_unfinished_backup(self):
		a = self.make_site("u5")
		doc = self.backup(a)
		frappe.db.set_value("Site Backup", doc.name, "private_status", "Skipped")
		with self.assertRaises(frappe.ValidationError):
			api.request_download(doc.name, "private")
		with self.assertRaises(frappe.ValidationError):
			api.request_download(doc.name, "../../etc/passwd")
		queued = service.create_record(self.make_site("u6"), "Onsite", "Manual", enqueue=False)
		with self.assertRaises(frappe.ValidationError):
			api.request_download(queued, "database")

	def test_delete_onsite_and_offsite_backups(self):
		a = self.make_site("x1")
		on = self.backup(a)
		self.set_settings(offsite_enabled=1, bucket="bk-test", access_key="AK")
		off = self.backup(a, "Offsite")
		api.delete_backup(on.name)
		self.assertEqual(frappe.db.get_value("Site Backup", on.name, "status"), "Deleted")
		self.assertIn("delete", self.host.actions())
		api.delete_backup(off.name)
		self.assertEqual(len(self.storage.deleted), 3)
		self.assertEqual(frappe.db.get_value("Site Backup", off.name, "status"), "Deleted")
		self.assertEqual(frappe.db.count("Backup Audit Log", {"action": "Delete", "site": a}), 2)
		self.assertEqual(api.list_backups(a), [])
		self.assertEqual(len(api.list_backups(a, include_deleted=1)), 2)

	def test_backup_in_use_by_a_restore_cannot_be_deleted(self):
		a = self.make_site("x2")
		doc = self.backup(a)
		frappe.db.set_value("Site Backup", doc.name, "in_use", 1)
		with self.assertRaises(frappe.ValidationError):
			api.delete_backup(doc.name)
		self.assertEqual(frappe.db.get_value("Site Backup", doc.name, "status"), "Completed")

	def test_completed_records_cannot_be_removed_from_the_desk_without_their_files(self):
		a = self.make_site("x3")
		doc = self.backup(a)
		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc("Site Backup", doc.name)

	def test_verify_marks_a_damaged_backup(self):
		a = self.make_site("x4")
		doc = self.backup(a)
		self.host.fail_actions.add("verify")
		self.assertFalse(api.verify_backup(doc.name)["verified"])
		self.assertEqual(frappe.db.get_value("Site Backup", doc.name, "verification_status"), "Failed")

	def test_settings_secret_is_never_returned_or_logged(self):
		s = frappe.get_single("Backup Settings")
		s.access_key, s.secret_key, s.bucket = "AKIATEST", SECRET, "bk-test"
		s.flags.ignore_validate = True
		s.save(ignore_permissions=True)
		frappe.db.commit()
		fresh = frappe.get_single("Backup Settings")
		self.assertNotEqual(fresh.secret_key, SECRET)
		self.assertNotIn(SECRET, json.dumps(fresh.as_dict(), default=str))
		self.assertEqual(fresh.get_password("secret_key"), SECRET)
		self.assertNotIn(SECRET, service.clean_error(Exception(f"denied: {SECRET}")))
		self.assertNotIn(SECRET, json.dumps(api.site_overview(self.make_site("x5")), default=str))

	def test_invalid_settings_are_rejected(self):
		s = frappe.get_single("Backup Settings")
		s.onsite_retention = 0
		with self.assertRaises(frappe.ValidationError):
			s.save()
		s = frappe.get_single("Backup Settings")
		s.offsite_enabled, s.bucket, s.access_key = 1, "", ""
		with self.assertRaises(frappe.ValidationError):
			s.save()
		frappe.db.rollback()


class TestRestore(BackupTestBase):
	def setUp(self):
		super().setUp()
		self.site = self.make_site("z1")
		self.runs = []
		self.fail_restore = []  # exceptions to raise, one per call of restore_site.yml

		def fake_run(site_doc, playbook, extra_vars=None, timeout=900):
			self.runs.append((playbook, dict(extra_vars or {})))
			if playbook == "restore_site.yml" and self.fail_restore:
				nxt = self.fail_restore.pop(0)
				if nxt:
					raise Exception(nxt)
			return {}

		from thinknxg_deploy.thinknxg_deploy.doctype.thinknxg_site.thinknxg_site import thinkNXGSite

		p = patch.object(thinkNXGSite, "_run", fake_run)
		p.start()
		self.addCleanup(p.stop)
		p = patch.object(thinkNXGSite, "get_password", lambda self, f=None, **k: "dbpass")
		p.start()
		self.addCleanup(p.stop)
		p = patch.object(restore.frappe, "enqueue", lambda *a, **k: None)
		p.start()
		self.addCleanup(p.stop)
		self.backup_doc = self.backup(self.site)
		self.host.calls.clear()

	def start(self, backup=None, database=1, public=1, private=1, confirm=None):
		backup = backup or self.backup_doc.name
		url = frappe.db.get_value("thinkNXG Site", self.site, "site_url")
		name = restore.request_restore(backup, database, public, private, url if confirm is None else confirm)
		restore.run_restore(name)
		return frappe.get_doc("Restore Run", name)

	def restore_runs(self):
		return [r for r in self.runs if r[0] == "restore_site.yml"]

	def test_full_restore_takes_a_safety_backup_first_and_restores_everything(self):
		run = self.start()
		self.assertEqual(run.status, "Completed")
		self.assertEqual(run.completed_components, "Database, Public files, Private files")
		self.assertTrue(run.safety_backup)
		safety = frappe.get_doc("Site Backup", run.safety_backup)
		self.assertEqual(
			(safety.trigger, safety.status, safety.backup_type),
			("Safety (before restore)", "Completed", "Onsite"),
		)
		# order: safety backup (create) happens before the restore playbook
		self.assertEqual(self.host.actions()[0], "create")
		args = self.restore_runs()[0][1]
		self.assertEqual(
			(args["restore_database"], args["restore_public"], args["restore_private"]), (True, True, True)
		)
		self.assertEqual(args["backup_dir"], self.backup_doc.storage_path)
		self.assertFalse(frappe.db.get_value("Site Backup", self.backup_doc.name, "in_use"))
		self.assertFalse(frappe.db.get_value("Site Backup", run.safety_backup, "in_use"))
		self.assertTrue(
			frappe.db.exists(
				"Backup Audit Log", {"action": "Restore Finished", "backup": self.backup_doc.name}
			)
		)

	def test_database_only_public_only_and_private_only(self):
		for flags, expected in (
			((1, 0, 0), "Database"),
			((0, 1, 0), "Public files"),
			((0, 0, 1), "Private files"),
		):
			self.runs.clear()
			run = self.start(database=flags[0], public=flags[1], private=flags[2])
			self.assertEqual(run.status, "Completed")
			self.assertEqual(run.completed_components, expected)
			args = self.restore_runs()[0][1]
			self.assertEqual(
				(args["restore_database"], args["restore_public"], args["restore_private"]),
				tuple(bool(f) for f in flags),
			)

	def test_restore_must_be_confirmed_with_the_site_url(self):
		with self.assertRaises(frappe.ValidationError):
			restore.request_restore(self.backup_doc.name, 1, 1, 1, "wrong.example.test")
		with self.assertRaises(frappe.ValidationError):
			restore.request_restore(self.backup_doc.name, 0, 0, 0, "bktz1.example.test")
		self.assertEqual(frappe.db.count("Restore Run", {"site": self.site}), 0)

	def test_only_completed_components_can_be_restored(self):
		frappe.db.set_value("Site Backup", self.backup_doc.name, "private_status", "Skipped")
		with self.assertRaises(frappe.ValidationError):
			self.start(private=1)
		deleted = self.backup(self.site)
		frappe.db.set_value("Site Backup", deleted.name, "status", "Deleted")
		with self.assertRaises(frappe.ValidationError):
			self.start(backup=deleted.name)

	def test_only_one_restore_at_a_time(self):
		url = frappe.db.get_value("thinkNXG Site", self.site, "site_url")
		restore.request_restore(self.backup_doc.name, 1, 0, 0, url)
		with self.assertRaises(frappe.ValidationError):
			restore.request_restore(self.backup_doc.name, 1, 0, 0, url)
		# and no backup may start while a restore is queued
		with self.assertRaises(frappe.ValidationError):
			service.create_record(self.site, "Onsite", "Manual", enqueue=False)

	def test_failed_restore_is_rolled_back_from_the_safety_backup(self):
		self.fail_restore = ["Restore failed at 'Load the database dump': boom", None]
		run = self.start()
		self.assertEqual(run.status, "Failed (rolled back)")
		self.assertIn("boom", run.error)
		calls = self.restore_runs()
		self.assertEqual(len(calls), 2)
		self.assertEqual(
			calls[1][1]["backup_dir"], frappe.db.get_value("Site Backup", run.safety_backup, "storage_path")
		)
		self.assertIn("Rolling back", run.log)

	def test_partial_failure_is_never_reported_as_success(self):
		self.fail_restore = [
			"Restore failed at 'Restore public files': tar error",
			"Restore failed at 'Load the database dump': again",
		]
		run = self.start()
		self.assertEqual(run.status, "Failed (partial)")
		self.assertIn("restore the safety backup", run.log.lower())
		self.assertFalse(frappe.db.get_value("Site Backup", self.backup_doc.name, "in_use"))

	def test_failure_before_anything_changes_does_not_trigger_a_rollback(self):
		self.fail_restore = [
			"Verify the backup before touching the site: database.sql.gz checksum does not match"
		]
		run = self.start()
		self.assertEqual(run.status, "Failed")
		self.assertEqual(len(self.restore_runs()), 1)  # no rollback run
		self.assertIn("Nothing was changed", run.log)

	def test_restore_is_not_started_when_the_safety_backup_fails(self):
		self.host.fail_for.add("bktz1.example.test")
		run = self.start()
		self.assertEqual(run.status, "Failed")
		self.assertIn("safety backup failed", run.error.lower())
		self.assertEqual(self.restore_runs(), [])

	def test_offsite_backup_is_downloaded_checked_and_staging_removed(self):
		self.set_settings(offsite_enabled=1, bucket="bk-test", access_key="AK")
		off = self.backup(self.site, "Offsite")
		self.host.calls.clear()
		run = self.start(backup=off.name, database=1, public=0, private=1)
		self.assertEqual(run.status, "Completed")
		fetch = next(c for c in self.host.calls if c[1] == "fetch")[2]
		self.assertEqual({d["component"] for d in fetch["plan_json"]["downloads"]}, {"database", "private"})
		self.assertTrue(all(d["sha256"] and d["size"] for d in fetch["plan_json"]["downloads"]))
		args = self.restore_runs()[0][1]
		self.assertEqual(args["backup_dir"], f"/home/bktz1/backups/restore-staging/{run.name}")
		self.assertEqual(self.host.actions()[-1], "unstage")

	def test_failed_download_of_an_offsite_backup_changes_nothing(self):
		self.set_settings(offsite_enabled=1, bucket="bk-test", access_key="AK")
		off = self.backup(self.site, "Offsite")
		self.host.fail_actions.add("fetch")
		run = self.start(backup=off.name)
		self.assertEqual(run.status, "Failed")
		self.assertEqual(self.restore_runs(), [])

	def test_restore_history_is_listed_per_site(self):
		self.start(database=1, public=0, private=0)
		rows = api.list_restores(self.site)
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0]["status"], "Completed")


class TestLegacyCleanup(BackupTestBase):
	def setUp(self):
		super().setUp()
		self.site = self.make_site("lg1")
		self.upgrades = []
		self.addCleanup(lambda: frappe.db.delete("Site Upgrade", {"site": self.site}))

	def prune(self):
		return service.prune_legacy(self.site)

	def args(self):
		return next(c for c in self.host.calls if c[1] == "prune_legacy")[2]

	def test_uses_the_configured_number_and_reports_what_was_removed(self):
		self.set_settings(legacy_retention=4)

		def ops(site_doc, extra, timeout=3600):
			self.host.calls.append((site_doc.site_url, extra["action"], dict(extra)))
			return result_with(
				{
					"ok": True,
					"removed": ["20260101000000", "20260102000000"],
					"skipped": [],
					"freed_bytes": 2048,
				}
			)

		with patch.object(service, "_ops", ops):
			out = self.prune()
		self.assertEqual((out["removed"], out["freed_bytes"]), (["20260101000000", "20260102000000"], 2048))
		self.assertEqual(self.args()["keep_count"], 4)
		self.assertTrue(
			frappe.db.exists("Backup Audit Log", {"action": "Retention Cleanup", "site": self.site})
		)

	def test_last_backup_and_the_latest_upgrade_backup_are_protected(self):
		frappe.db.set_value(
			"thinkNXG Site", self.site, "last_backup_path", "/home/bktlg1/backups/20260105000000"
		)
		self.assertEqual(service.protected_legacy_ids(self.site), ["20260105000000"])
		frappe.get_doc(
			{
				"doctype": "Site Upgrade",
				"site": self.site,
				"status": "Completed",
				"backup_path": "/home/bktlg1/backups/20260106000000",
			}
		).db_insert()
		self.assertEqual(service.protected_legacy_ids(self.site), ["20260105000000", "20260106000000"])

	def test_not_a_backup_path_is_ignored(self):
		frappe.db.set_value("thinkNXG Site", self.site, "last_backup_path", "/home/x/backups/onsite")
		self.assertEqual(service.protected_legacy_ids(self.site), [])

	def test_sites_that_are_not_deployed_are_left_alone(self):
		stopped = self.make_site("lg2", status="Stopped")
		self.assertEqual(service.prune_legacy(stopped)["removed"], [])
		self.assertEqual(self.host.calls, [])

	def test_daily_job_continues_after_a_failing_site(self):
		other = self.make_site("lg3")
		self.host.fail_actions.add("prune_legacy")
		with patch.object(service.frappe, "log_error") as log:
			service.prune_legacy_all()
		self.assertEqual(self.host.actions().count("prune_legacy"), 2)
		self.assertTrue(any(other in str(c) for c in log.call_args_list))

	def test_api_requires_site_access(self):
		self.make_user_for_site()

	def make_user_for_site(self):
		email = "bklegacy@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": "Lg",
					"send_welcome_email": 0,
					"roles": [{"role": "thinkNXG Deploy User"}],
				}
			).insert(ignore_permissions=True)
		frappe.set_user(email)
		try:
			with self.assertRaises(frappe.PermissionError):
				api.clean_old_backups(self.site)
		finally:
			frappe.set_user("Administrator")
