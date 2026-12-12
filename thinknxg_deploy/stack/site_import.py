"""Turn a server scan (discover_benches.py) into importable sites.

Pure functions; nothing here depends on Frappe.
"""

from __future__ import annotations

import re

DEPLOYMENT_DOCKER = "Docker"
DEPLOYMENT_BENCH = "Bench"


def compose_project_name(bench_name: str) -> str:
	"""Compose project name thinkNXG Deploy uses for a bench (see playbooks)."""
	return re.sub(r"[^a-zA-Z0-9_-]", "_", bench_name or "").lower()


def repo_key(url: str) -> str:
	"""Comparable form of a repository URL: host/owner/name, lower case,
	without scheme, credentials, ".git" or a trailing slash."""
	url = (url or "").strip().lower()
	url = re.sub(r"^[a-z][a-z0-9+.-]*://", "", url)
	url = re.sub(r"^[^/@]*@", "", url)
	url = re.sub(r"^([^/:]+):(?!\d)", r"\1/", url)  # git@host:owner/repo
	url = re.sub(r"^([^/:]+):\d+/", r"\1/", url)  # host:port/
	url = url.rstrip("/")
	return url[:-4] if url.endswith(".git") else url


def candidate_id(bench_key: str, site: str) -> str:
	return f"{bench_key}|{site}"


def candidates(
	scan: dict, managed_benches: dict[str, str] | None = None, imported: dict | None = None
) -> list:
	"""One row per site found.

	managed_benches: {compose project name: thinkNXG Site name} of sites this
	app deployed on the server; they are already managed and not offered.
	imported: {candidate id: Imported Site name} of sites imported before.
	"""
	managed_benches = managed_benches or {}
	imported = imported or {}
	rows = []
	for bench in scan.get("benches") or []:
		key = bench.get("key") or ""
		managed = (
			managed_benches.get(bench.get("compose_project") or "")
			if bench.get("deployment") == DEPLOYMENT_DOCKER
			else None
		)
		sites = bench.get("sites") or []
		common = {
			"deployment": bench.get("deployment") or "",
			"bench_path": bench.get("bench_path") or "",
			"compose_project": bench.get("compose_project") or "",
			"container": bench.get("container") or "",
			"docker_image": bench.get("docker_image") or "",
			"framework_version": bench.get("framework_version") or "",
			"running": bench.get("running"),
			"bench_apps": len(bench.get("apps") or []),
			"error": bench.get("error") or "",
			"managed_by": managed or "",
		}
		if not sites:
			rows.append({**common, "id": "", "site": "", "site_apps": None, "imported_as": ""})
			continue
		for site in sites:
			cid = candidate_id(key, site.get("site") or "")
			installed = site.get("apps")
			rows.append(
				{
					**common,
					"id": cid,
					"site": site.get("site") or "",
					"site_apps": len(installed) if isinstance(installed, list) else None,
					"imported_as": imported.get(cid, ""),
				}
			)
	return rows


def site_record(scan: dict, cid: str) -> dict | None:
	"""Field values of an Imported Site for candidate id ``cid``, or None."""
	bench_key, _, site_name = cid.partition("|")
	for bench in scan.get("benches") or []:
		if bench.get("key") != bench_key:
			continue
		for site in bench.get("sites") or []:
			if site.get("site") != site_name:
				continue
			installed = site.get("apps")
			known = isinstance(installed, list)
			installed_set = set(installed or [])
			running = bench.get("running")
			apps = [
				{
					"app": app.get("app") or "",
					"version": app.get("version") or "",
					"branch": app.get("branch") or "",
					"commit": app.get("commit") or "",
					"repo_url": app.get("repo_url") or "",
					"installed_on_site": 1 if (known and app.get("app") in installed_set) else 0,
				}
				for app in bench.get("apps") or []
			]
			if known:
				# Installed on the site but missing from the bench (left behind after an uninstall).
				bench_apps = {a["app"] for a in apps}
				apps += [
					{
						"app": name,
						"version": "",
						"branch": "",
						"commit": "",
						"repo_url": "",
						"installed_on_site": 1,
					}
					for name in installed
					if name not in bench_apps
				]
			return {
				"scan_key": cid,
				"site_name": site_name,
				"deployment": bench.get("deployment") or "",
				"bench_path": bench.get("bench_path") or "",
				"bench_owner": bench.get("owner") or "",
				"compose_project": bench.get("compose_project") or "",
				"compose_dir": bench.get("compose_dir") or "",
				"container": bench.get("container") or "",
				"docker_image": bench.get("docker_image") or "",
				"framework_version": bench.get("framework_version") or "",
				"status": "Unknown" if running is None else ("Running" if running else "Stopped"),
				"site_apps_known": 1 if known else 0,
				"apps": apps,
			}
	return None
