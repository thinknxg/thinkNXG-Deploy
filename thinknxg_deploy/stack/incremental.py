"""Helpers for incremental (fast) upgrade builds."""

MARKER = "THINKNXG_INCREMENTAL_UNSUPPORTED"
DEFAULT_REASON = "the incremental build failed"


def failure_reason(message: str) -> str:
	"""Short reason from a failed incremental build's (already redacted) message.

	The playbook prefixes its failures with MARKER, and the in-image script
	prints "MARKER <reason>" to the build log, whose last lines end up in the
	message separated by " | ".
	"""
	reasons = []
	for part in (message or "").split(MARKER)[1:]:
		text = part.strip()
		if not text or text.startswith("Image build failed"):
			continue
		reasons.append(text.split(" | ")[0].strip(" ."))
	return reasons[-1][:300] if reasons else DEFAULT_REASON
