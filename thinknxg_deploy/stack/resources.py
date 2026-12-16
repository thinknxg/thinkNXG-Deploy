"""Resource profiles for a site's stack, and analysis of what is using a server.

Plain Python (no Frappe), so it can be tested on its own.

A profile changes only how the containers share the machine: relative CPU priority
(``cpu_shares``), optional hard caps (``cpus`` / ``mem_limit``) and the number of web workers.
It never changes data, images or volumes. "Standard" is exactly what the stack ships with.
"""

from __future__ import annotations

import re
from typing import Any

MARK = "# thinknxg-resources"

SERVICES = (
	"backend",
	"frontend",
	"websocket",
	"queue-short",
	"queue-long",
	"scheduler",
	"db",
	"redis-cache",
	"redis-queue",
)

PROFILES: dict[str, dict[str, Any]] = {
	"Standard": {
		"summary": "The stack as shipped. No priorities or limits.",
		"gunicorn_workers": 2,
		"gunicorn_threads": 4,
		"services": {},
	},
	"Light": {
		"summary": (
			"Web requests and the database get CPU priority over background jobs, so a busy queue "
			"cannot slow the site or its neighbours down. Nothing is capped, so idle CPU is still usable."
		),
		"gunicorn_workers": 2,
		"gunicorn_threads": 2,
		"services": {
			"backend": {"cpu_shares": 2048},
			"db": {"cpu_shares": 2048},
			"frontend": {"cpu_shares": 1536},
			"queue-short": {"cpu_shares": 512},
			"queue-long": {"cpu_shares": 512},
			"scheduler": {"cpu_shares": 256},
			"websocket": {"cpu_shares": 512},
		},
	},
	"Minimal": {
		"summary": (
			"For small sites on a shared server: Light, plus hard CPU and memory caps and one web "
			"worker. A site can no longer use more than its share, but it is slower under load and "
			"a worker that passes its memory cap is restarted."
		),
		"gunicorn_workers": 1,
		"gunicorn_threads": 4,
		"services": {
			"backend": {"cpu_shares": 2048, "cpus": "1.0", "mem_limit": "1g"},
			"db": {"cpu_shares": 2048, "cpus": "1.0"},
			"frontend": {"cpu_shares": 1536, "cpus": "0.5", "mem_limit": "256m"},
			"queue-short": {"cpu_shares": 512, "cpus": "0.5", "mem_limit": "768m"},
			"queue-long": {"cpu_shares": 512, "cpus": "0.5", "mem_limit": "1g"},
			"scheduler": {"cpu_shares": 256, "cpus": "0.25", "mem_limit": "512m"},
			"websocket": {"cpu_shares": 512, "cpus": "0.25", "mem_limit": "256m"},
		},
	},
}

KEY_ORDER = ("cpu_shares", "cpus", "mem_limit")


def profile_names() -> list[str]:
	return list(PROFILES)


def profile_vars(name: str | None) -> dict[str, Any]:
	"""Variables the compose template and the apply playbook both use.

	``resource_lines`` maps a service to the exact YAML lines to add to it (without indentation or
	marker), so the template and the in-place edit can never disagree."""
	profile = PROFILES.get(name or "Standard") or PROFILES["Standard"]
	lines: dict[str, list[str]] = {}
	for service, limits in profile["services"].items():
		items = []
		for key in KEY_ORDER:
			if key in limits:
				value = limits[key]
				items.append(f'{key}: "{value}"' if key == "cpus" else f"{key}: {value}")
		lines[service] = items
	return {
		"gunicorn_workers": profile["gunicorn_workers"],
		"gunicorn_threads": profile["gunicorn_threads"],
		"resource_lines": lines,
	}


# ---------------------------------------------------------------------------
# Reading `docker stats` / `docker system df` output
# ---------------------------------------------------------------------------

_UNITS = {"b": 1, "kb": 1000, "mb": 1000**2, "gb": 1000**3, "tb": 1000**4}
_BIN = {"kib": 1024, "mib": 1024**2, "gib": 1024**3, "tib": 1024**4}


def parse_size(text: str | None) -> int:
	"""'1.5GiB' / '300MB' / '2.1kB' / '0B' to bytes. Unknown text is 0."""
	m = re.match(r"^\s*([0-9]*\.?[0-9]+)\s*([A-Za-z]+)", text or "")
	if not m:
		return 0
	unit = m.group(2).lower()
	factor = _BIN.get(unit) or _UNITS.get(unit)
	return int(float(m.group(1)) * factor) if factor else 0


def parse_percent(text: str | None) -> float:
	try:
		return float((text or "0").strip().rstrip("%"))
	except ValueError:
		return 0.0


def project_of(bench_name: str) -> str:
	"""The compose project name the app uses for a bench."""
	return re.sub(r"[^a-zA-Z0-9_-]", "_", bench_name or "").lower()


def _label(value: str | None) -> str:
	"""Docker prints "<no value>" for a label a container does not have."""
	return "" if not value or value == "<no value>" else value


def summarise(usage: dict[str, Any]) -> dict[str, Any]:
	"""Group the per-container figures by compose project (one project is one site's stack)."""
	projects: dict[str, dict[str, Any]] = {}
	containers = []
	for c in usage.get("containers", []):
		cpu = parse_percent(c.get("cpu"))
		mem = parse_size((c.get("mem") or "").split("/")[0])
		row = {
			"name": c.get("name", ""),
			"project": _label(c.get("project")),
			"service": _label(c.get("service")),
			"cpu_cores": round(cpu / 100, 2),
			"mem_bytes": mem,
			"restarts": int(c.get("restarts") or 0),
			"state": c.get("state", ""),
			"limited": bool(
				c.get("cpus") or c.get("mem_limit") or (c.get("cpu_shares") not in (None, 0, 1024))
			),
			"log_bytes": int(c.get("log_bytes") or 0),
		}
		containers.append(row)
		key = row["project"] or row["name"]
		p = projects.setdefault(
			key,
			{
				"project": key,
				"cpu_cores": 0.0,
				"mem_bytes": 0,
				"containers": 0,
				"problems": 0,
				"log_bytes": 0,
			},
		)
		p["cpu_cores"] = round(p["cpu_cores"] + row["cpu_cores"], 2)
		p["mem_bytes"] += mem
		p["containers"] += 1
		p["log_bytes"] += row["log_bytes"]
		if row["state"] in ("restarting", "dead") or row["restarts"] >= 3:
			p["problems"] += 1
	containers.sort(key=lambda r: (-r["cpu_cores"], -r["mem_bytes"]))
	sites = sorted(projects.values(), key=lambda r: (-r["cpu_cores"], -r["mem_bytes"]))
	return {"sites": sites, "containers": containers}


def _fmt_gb(n: float) -> str:
	return f"{n / 1024**3:.1f} GB"


def recommend(
	summary: dict[str, Any], usage: dict[str, Any], metrics: dict[str, Any] | None
) -> list[dict[str, str]]:
	"""Plain-language findings, most important first. Each is backed by a measured number."""
	out: list[dict[str, str]] = []
	metrics = metrics or {}
	cores = metrics.get("cores") or 0
	containers, sites = summary["containers"], summary["sites"]
	total_cpu = sum(c["cpu_cores"] for c in containers)

	for c in containers:
		if c["state"] == "restarting" or c["restarts"] >= 3:
			out.append(
				{
					"level": "bad",
					"title": f"{c['name']} keeps restarting",
					"detail": f"It has restarted {c['restarts']} times. A container that crashes in a loop uses CPU every time it starts. Check the site's logs and fix or stop it.",
					"action": "logs",
				}
			)

	load = metrics.get("load") or []
	if cores and len(load) == 3 and load[2] > 0 and load[0] > 2 * load[2] and load[0] > cores * 0.8:
		out.append(
			{
				"level": "info",
				"title": "The load is a recent spike",
				"detail": f"Load is {load[0]:.1f} now against {load[2]:.1f} over the last 15 minutes. Builds, backups, migrations and the first minutes after a reboot cause this. Measure again in a few minutes before changing anything.",
				"action": "none",
			}
		)

	if sites and total_cpu > 0:
		top = sites[0]
		share = top["cpu_cores"] / total_cpu
		if len(sites) > 1 and share >= 0.6 and top["cpu_cores"] >= 0.5:
			out.append(
				{
					"level": "warn",
					"title": f"{top['project']} uses {share:.0%} of the container CPU",
					"detail": f"It is using {top['cpu_cores']} of {cores or '?'} cores. Give the other sites priority with the Light profile, or cap it with Minimal.",
					"action": f"profile:{top['project']}",
				}
			)
		unprioritised = [s for s in sites if s["cpu_cores"] >= 0.3]
		if cores and total_cpu >= cores * 0.7 and unprioritised:
			out.append(
				{
					"level": "warn",
					"title": "Containers together are using most of the CPU",
					"detail": f"They use {total_cpu:.1f} of {cores} cores. Apply the Light profile to the busy sites so web requests and the database keep priority over background jobs.",
					"action": "profile",
				}
			)

	host = [
		p for p in usage.get("host_top", []) if p.get("comm") not in {c.get("service") for c in containers}
	]
	hog = next(
		(p for p in host if parse_percent(p.get("cpu")) >= 50 and p.get("comm") not in _CONTAINER_PROCS), None
	)
	if hog:
		out.append(
			{
				"level": "warn",
				"title": f"A process outside the containers is busy: {hog['comm']}",
				"detail": f"{hog['comm']} is using {parse_percent(hog['cpu']):.0f}% of a core. If it is a package update or a build it will finish by itself; otherwise check it on the server.",
				"action": "none",
			}
		)

	disk_total, disk_used = metrics.get("disk_total") or 0, metrics.get("disk_used") or 0
	reclaim = sum(parse_size((r.get("reclaimable") or "").split("(")[0]) for r in usage.get("docker_df", []))
	logs = sum(c["log_bytes"] for c in containers)
	if disk_total and disk_used / disk_total >= 0.85:
		pct = disk_used * 100 // disk_total
		out.append(
			{
				"level": "bad" if pct >= 90 else "warn",
				"title": f"The disk is {pct}% full",
				"detail": (
					f"Docker reports about {_fmt_gb(reclaim)} as unused (images older than a week and build cache are cleared; images a site or rollback needs are kept) and container logs use {_fmt_gb(logs)}. "
					"A full disk makes databases and builds fail and slows everything down. Free space, and remove old backups if they are kept on this server."
				),
				"action": "cleanup",
			}
		)
	elif reclaim >= 2 * 1024**3 or logs >= 1024**3:
		out.append(
			{
				"level": "info",
				"title": "Space can be reclaimed",
				"detail": f"Docker reports about {_fmt_gb(reclaim)} as unused (images older than a week and build cache are cleared; images a site or rollback needs are kept) and container logs use {_fmt_gb(logs)}.",
				"action": "cleanup",
			}
		)

	mem_total, mem_used = metrics.get("mem_total") or 0, metrics.get("mem_used") or 0
	if mem_total and mem_used / mem_total >= 0.85:
		out.append(
			{
				"level": "warn",
				"title": f"Memory is {mem_used * 100 // mem_total}% used",
				"detail": "When memory runs out the server swaps and the CPU is spent waiting. Use the Minimal profile on small sites or stop sites that are not used.",
				"action": "profile",
			}
		)
	if not out:
		out.append(
			{
				"level": "ok",
				"title": "No problems found",
				"detail": "Nothing in this measurement needs action.",
				"action": "none",
			}
		)
	order = {"bad": 0, "warn": 1, "info": 2, "ok": 3}
	return sorted(out, key=lambda r: order[r["level"]])


# Names of processes that are the containers' own workloads seen from the host.
_CONTAINER_PROCS = {
	"gunicorn",
	"python",
	"python3",
	"node",
	"nginx",
	"mariadbd",
	"mysqld",
	"redis-server",
	"bench",
	"containerd-shim",
	"dockerd",
	"containerd",
	"docker",
	"runc",
	# our own measuring tools
	"ps",
	"sudo",
	"ssh",
	"sshd",
	"journalctl",
}
