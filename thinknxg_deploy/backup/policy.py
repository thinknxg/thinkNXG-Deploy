"""Scheduling and retention rules. Pure functions, no Frappe, easy to test."""

from datetime import datetime, timedelta


def new_backup_id(now: datetime, taken: set[str] | None = None) -> str:
	"""UTC timestamp id, bumped by a second while it collides with an existing one."""
	taken = taken or set()
	moment = now
	while moment.strftime("%Y-%m-%d_%H%M%S") in taken:
		moment += timedelta(seconds=1)
	return moment.strftime("%Y-%m-%d_%H%M%S")


def is_due(reference: datetime | None, interval_hours: float, now: datetime) -> bool:
	"""True when no backup is on record, or the last one is at least `interval_hours` old.

	A missed run (server down, scheduler stopped) is therefore made up once at
	the next tick, never several times.
	"""
	if reference is None:
		return True
	return now - reference >= timedelta(hours=max(interval_hours, 0.25))


def next_due(reference: datetime | None, interval_hours: float, now: datetime) -> datetime:
	"""When the next scheduled backup is expected (now, if one is already due)."""
	if reference is None:
		return now
	return max(reference + timedelta(hours=max(interval_hours, 0.25)), now)


def retry_delay_minutes(base_minutes: int, attempt: int) -> int:
	"""Delay before retry number `attempt` (1-based): base, 2x base, 4x base ... capped at 24 h."""
	return min(max(base_minutes, 1) * (2 ** max(attempt - 1, 0)), 24 * 60)


def select_prunable(rows: list[dict], keep: int) -> list[dict]:
	"""Pick the backups to delete so that at most `keep` successful ones remain.

	rows: dicts with name, status, in_use, completed_at (datetime). Only
	completed backups count. The newest `keep` are always kept (never fewer
	than one, so the latest successful backup can never be selected), and a
	backup that is in use by a restore is never selected.
	"""
	keep = max(int(keep), 1)
	done = sorted(
		(r for r in rows if r.get("status") == "Completed"),
		key=lambda r: (r["completed_at"], r["name"]),
		reverse=True,
	)
	return [r for r in done[keep:] if not r.get("in_use")]
