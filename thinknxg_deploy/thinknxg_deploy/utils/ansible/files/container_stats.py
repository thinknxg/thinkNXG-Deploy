#!/usr/bin/env python3
"""Read-only snapshot of what the Docker containers and host processes are using.

Prints: THINKNXG_USAGE {json}. Needs permission to talk to Docker (run it as root)."""

import json
import os
import subprocess
import time


def run(args, timeout=60):
	try:
		return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout
	except (OSError, subprocess.SubprocessError):
		return ""


def cpu_snapshot():
	"""{pid: (name, cpu ticks)} for every process, from /proc."""
	out = {}
	for pid in os.listdir("/proc"):
		if not pid.isdigit():
			continue
		try:
			with open(f"/proc/{pid}/stat") as fh:
				data = fh.read()
		except OSError:
			continue
		# the name is in parentheses and may contain spaces
		name = data[data.index("(") + 1 : data.rindex(")")]
		fields = data[data.rindex(")") + 2 :].split()
		out[pid] = (name, int(fields[11]) + int(fields[12]))
	return out


def busiest_processes(seconds=1.0, limit=8):
	"""What is using CPU *now* (not averaged over the process's lifetime like `ps`)."""
	first = cpu_snapshot()
	time.sleep(seconds)
	second = cpu_snapshot()
	ticks = os.sysconf("SC_CLK_TCK")
	me = str(os.getpid())
	rows = []
	for pid, (name, t2) in second.items():
		if pid == me or pid not in first:
			continue
		pct = (t2 - first[pid][1]) / ticks / seconds * 100
		if pct >= 1:
			rows.append({"pid": pid, "comm": name, "cpu": f"{pct:.0f}", "mem": ""})
	rows.sort(key=lambda r: -float(r["cpu"]))
	return rows[:limit]


def main():
	out = {"containers": [], "host_top": [], "docker_df": [], "journal": ""}
	stats = {}
	for line in run(["docker", "stats", "--no-stream", "--format", "{{json .}}"]).splitlines():
		try:
			row = json.loads(line)
		except ValueError:
			continue
		stats[row.get("Name")] = {"cpu": row.get("CPUPerc"), "mem": row.get("MemUsage")}

	fmt = (
		'{{.Name}}\t{{index .Config.Labels "com.docker.compose.project"}}\t'
		'{{index .Config.Labels "com.docker.compose.service"}}\t{{.State.Status}}\t{{.RestartCount}}\t'
		"{{.HostConfig.NanoCpus}}\t{{.HostConfig.Memory}}\t{{.HostConfig.CpuShares}}\t{{.LogPath}}"
	)
	ids = run(["docker", "ps", "-aq"]).split()
	if ids:
		for line in run(["docker", "inspect", "--format", fmt, *ids]).splitlines():
			p = line.split("\t")
			if len(p) < 9:
				continue
			name = p[0].lstrip("/")
			try:
				log_bytes = os.stat(p[8]).st_size if p[8] else 0
			except OSError:
				log_bytes = 0
			s = stats.get(name, {})
			out["containers"].append(
				{
					"name": name,
					"project": "" if p[1] == "<no value>" else p[1],
					"service": "" if p[2] == "<no value>" else p[2],
					"state": p[3],
					"restarts": int(p[4] or 0),
					"cpus": int(p[5] or 0),
					"mem_limit": int(p[6] or 0),
					"cpu_shares": int(p[7] or 0),
					"log_bytes": log_bytes,
					"cpu": s.get("cpu", "0%"),
					"mem": s.get("mem", "0B / 0B"),
				}
			)

	out["host_top"] = busiest_processes()

	for line in run(["docker", "system", "df", "--format", "{{json .}}"]).splitlines():
		try:
			row = json.loads(line)
		except ValueError:
			continue
		out["docker_df"].append(
			{
				"type": row.get("Type"),
				"count": row.get("TotalCount"),
				"size": row.get("Size"),
				"reclaimable": row.get("Reclaimable"),
			}
		)
	out["journal"] = run(["journalctl", "--disk-usage"]).strip()[:200]
	print("THINKNXG_USAGE " + json.dumps(out))


main()
