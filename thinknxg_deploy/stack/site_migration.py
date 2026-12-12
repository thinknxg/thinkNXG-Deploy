"""Plan the move of an imported site onto a thinkNXG-built stack.

Pure functions; nothing here depends on Frappe. The inputs are plain dicts
made from an ``Imported Site`` (what a server scan found) and from the catalog
(``Apps`` and ``App Version`` records).
"""

from __future__ import annotations

import re

from .site_import import repo_key

BENCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,252}$")
COUNTED_DOCTYPES = ("User", "File")


def suggest_bench_name(site_name: str, taken: set[str] | None = None) -> str:
	"""Bench name for the new stack, from the site's domain ("erp.example.com" -> "erp-example-com")."""
	base = re.sub(r"[^A-Za-z0-9_-]+", "-", (site_name or "").strip().lower()).strip("-_") or "site"
	base = base[:56]
	taken = {t.lower() for t in (taken or set())}
	name, n = base, 1
	while name.lower() in taken:
		n += 1
		name = f"{base}-{n}"
	return name


def is_domain(value: str) -> bool:
	return bool(DOMAIN_RE.match(value or ""))


def major_of(version: str) -> int | None:
	match = re.match(r"^\s*v?(\d+)\.", version or "") or re.match(r"^\s*v?(\d+)\s*$", version or "")
	return int(match.group(1)) if match else None


def plan(
	imported: dict,
	apps_catalog: list[dict],
	versions: list[dict],
	*,
	accept_local_changes: bool = False,
) -> dict:
	"""What would be rebuilt, and what blocks it.

	imported:      {"site_apps_known", "framework_version", "apps": [{app, version, branch,
	               commit, repo_url, installed_on_site, has_local_changes}]}
	apps_catalog:  [{"name", "scrubbed_name", "repo_url", "branch", "is_framework"}]
	versions:      [{"name", "major", "enabled"}]

	Returns {"ok", "errors", "warnings", "version", "framework": {...}, "apps": [...]}.
	"""
	errors, warnings = [], []
	by_repo = {}
	for entry in apps_catalog:
		if entry.get("repo_url"):
			by_repo.setdefault(repo_key(entry["repo_url"]), entry)

	if not imported.get("site_apps_known"):
		errors.append(
			"The apps installed on this site could not be read during the scan (is its database "
			"reachable?). Scan the server again."
		)

	apps = imported.get("apps") or []
	framework_row = next((a for a in apps if a.get("app") == "frappe"), None)
	version_name = None
	major = major_of(imported.get("framework_version") or (framework_row or {}).get("version") or "")
	if major is None:
		errors.append("The framework version of this bench is unknown.")
	else:
		match = [v for v in versions if v.get("major") == major and v.get("enabled", 1)]
		if match:
			version_name = match[0]["name"]
		else:
			errors.append(f"No enabled framework version {major} is set up in thinkNXG Deploy.")

	framework = None
	if framework_row:
		entry = by_repo.get(repo_key(framework_row.get("repo_url") or ""))
		if not framework_row.get("repo_url"):
			errors.append("The framework has no git repository recorded, so it cannot be rebuilt.")
		elif not entry or not entry.get("is_framework"):
			errors.append(
				f"The framework comes from {framework_row['repo_url']}, which is not a framework "
				"in the app catalog. Add it to the catalog first."
			)
		else:
			framework = {
				"app": entry["name"],
				"ref": framework_row.get("branch") or entry.get("branch") or "",
				"commit": framework_row.get("commit") or "",
				"repo_url": framework_row["repo_url"],
			}
			if not framework["commit"]:
				errors.append("The framework's commit is unknown, so the same code cannot be rebuilt.")
			if framework_row.get("has_local_changes") and not accept_local_changes:
				errors.append("The framework has local changes that a rebuild would lose.")

	rows = []
	for app in apps:
		name = app.get("app")
		if name == "frappe" or not app.get("installed_on_site"):
			continue
		label = name
		if not app.get("repo_url"):
			errors.append(
				f"{label}: no git repository recorded (not a git checkout), so it cannot be rebuilt."
			)
			continue
		entry = by_repo.get(repo_key(app["repo_url"]))
		if not entry:
			errors.append(
				f"{label}: {app['repo_url']} is not in the app catalog. Add it to the catalog first."
			)
			continue
		if entry.get("is_framework"):
			errors.append(f"{label}: matches a framework entry in the catalog, not an app.")
			continue
		if not app.get("commit"):
			errors.append(f"{label}: its commit is unknown, so the same code cannot be rebuilt.")
			continue
		if not app.get("branch"):
			warnings.append(
				f"{label}: no branch recorded (detached checkout); the catalog branch is used with the "
				"exact commit."
			)
		if app.get("has_local_changes"):
			message = f"{label}: has changes that are not committed; a rebuild uses the committed code only."
			if accept_local_changes:
				warnings.append(message)
			else:
				errors.append(message + " Commit and push them, or accept the loss when you start.")
		rows.append(
			{
				"app": entry["name"],
				"package": entry.get("scrubbed_name") or name,
				"ref": app.get("branch") or entry.get("branch") or "",
				"ref_type": "Branch",
				"commit": app["commit"],
				"version": app.get("version") or "",
				"repo_url": app["repo_url"],
			}
		)

	missing = [a["app"] for a in apps if a.get("app") != "frappe" and not a.get("installed_on_site")]
	if missing:
		warnings.append(
			"On the bench but not installed on this site (not carried over): " + ", ".join(sorted(missing))
		)
	if not rows:
		warnings.append("No apps besides the framework are installed on this site.")

	return {
		"ok": not errors,
		"errors": errors,
		"warnings": warnings,
		"version": version_name,
		"framework": framework,
		"apps": rows,
	}


def image_rows(report: dict) -> list[dict]:
	"""``Custom Image`` app rows that rebuild exactly the code the site runs now."""
	return [
		{
			"app_name": row["app"],
			"ref_type": row["ref_type"],
			"ref": row["ref"],
			"pin_commit": 1,
			"resolved_commit": row["commit"],
		}
		for row in report["apps"]
	]


def compare_counts(old: dict, new: dict) -> list[str]:
	"""Differences between record counts of the old and the new site."""
	problems = []
	for doctype in COUNTED_DOCTYPES:
		if old.get(doctype) is None or new.get(doctype) is None:
			problems.append(f"{doctype}: could not be counted")
		elif old[doctype] != new[doctype]:
			problems.append(f"{doctype}: {old[doctype]} on the old site, {new[doctype]} on the new one")
	return problems


def parse_counts(output: str) -> dict:
	"""Counts printed by the playbooks as ``COUNT <doctype> <n>`` lines."""
	counts = {}
	for line in (output or "").splitlines():
		match = re.match(r"^COUNT (.+?) (\d+)\s*$", line.strip())
		if match:
			counts[match.group(1)] = int(match.group(2))
	return counts
