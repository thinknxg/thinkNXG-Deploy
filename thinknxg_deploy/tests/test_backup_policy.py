"""Scheduling, retry and retention rules."""

import unittest
from datetime import datetime, timedelta

from thinknxg_deploy.backup import policy

NOW = datetime(2026, 12, 13, 12, 0, 0)


def row(name, hours_ago, status="Completed", in_use=0):
	return {
		"name": name,
		"status": status,
		"in_use": in_use,
		"completed_at": NOW - timedelta(hours=hours_ago),
	}


class ScheduleTests(unittest.TestCase):
	def test_never_backed_up_is_due(self):
		self.assertTrue(policy.is_due(None, 24, NOW))

	def test_due_exactly_after_the_interval(self):
		self.assertFalse(policy.is_due(NOW - timedelta(hours=23, minutes=59), 24, NOW))
		self.assertTrue(policy.is_due(NOW - timedelta(hours=24), 24, NOW))

	def test_interval_is_configurable(self):
		last = NOW - timedelta(hours=7)
		self.assertTrue(policy.is_due(last, 6, NOW))
		self.assertFalse(policy.is_due(last, 12, NOW))

	def test_missed_runs_are_made_up_once(self):
		# three days without a backup: a single run is due, then the clock restarts
		self.assertTrue(policy.is_due(NOW - timedelta(days=3), 24, NOW))
		self.assertFalse(policy.is_due(NOW, 24, NOW + timedelta(hours=1)))

	def test_next_due(self):
		last = NOW - timedelta(hours=10)
		self.assertEqual(policy.next_due(last, 24, NOW), last + timedelta(hours=24))
		self.assertEqual(policy.next_due(NOW - timedelta(days=5), 24, NOW), NOW)

	def test_retry_backoff_doubles_and_is_capped(self):
		self.assertEqual([policy.retry_delay_minutes(15, n) for n in (1, 2, 3)], [15, 30, 60])
		self.assertEqual(policy.retry_delay_minutes(15, 20), 24 * 60)

	def test_backup_ids_are_unique_per_site(self):
		first = policy.new_backup_id(NOW)
		self.assertEqual(first, "2026-12-13_120000")
		self.assertEqual(policy.new_backup_id(NOW, {first}), "2026-12-13_120001")


class RetentionTests(unittest.TestCase):
	def test_deletes_only_the_oldest_beyond_the_limit(self):
		rows = [row(f"b{i}", i * 24) for i in range(10)]  # b0 newest ... b9 oldest
		self.assertEqual({r["name"] for r in policy.select_prunable(rows, 7)}, {"b7", "b8", "b9"})

	def test_nothing_to_delete_within_the_limit(self):
		self.assertEqual(policy.select_prunable([row("a", 1), row("b", 2)], 7), [])

	def test_latest_successful_backup_is_never_selected(self):
		rows = [row("new", 1), row("old", 50)]
		self.assertEqual([r["name"] for r in policy.select_prunable(rows, 0)], ["old"])
		self.assertEqual(policy.select_prunable([row("only", 1)], 0), [])

	def test_failed_backups_do_not_count_toward_the_limit(self):
		rows = [row("f1", 1, "Failed"), row("f2", 2, "Failed"), row("ok1", 30), row("ok2", 60)]
		self.assertEqual(policy.select_prunable(rows, 2), [])

	def test_backup_in_use_by_a_restore_is_never_selected(self):
		rows = [row("new", 1), row("busy", 100, in_use=1), row("old", 200)]
		self.assertEqual([r["name"] for r in policy.select_prunable(rows, 1)], ["old"])
