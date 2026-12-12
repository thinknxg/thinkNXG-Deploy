#!/usr/bin/env python3
"""Read-only resource snapshot of a Linux host. Prints: THINKNXG_METRICS {json}"""

import json
import os
import platform
import shutil
import time


def cpu_times():
	with open("/proc/stat") as fh:
		parts = fh.readline().split()[1:]
	vals = [int(x) for x in parts]
	idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
	return idle, sum(vals)


def os_name():
	try:
		with open("/etc/os-release") as fh:
			data = dict(line.strip().split("=", 1) for line in fh if "=" in line)
		return data.get("PRETTY_NAME", "").strip('"') or platform.system()
	except OSError:
		return platform.system()


def main():
	out = {"os": os_name(), "kernel": platform.release(), "cores": os.cpu_count()}
	idle1, total1 = cpu_times()
	time.sleep(1)
	idle2, total2 = cpu_times()
	dt = total2 - total1
	out["cpu_percent"] = round(100.0 * (1 - (idle2 - idle1) / dt), 1) if dt else None
	mem = {}
	with open("/proc/meminfo") as fh:
		for line in fh:
			k, v = line.split(":", 1)
			mem[k] = int(v.split()[0]) * 1024
	total = mem.get("MemTotal", 0)
	avail = mem.get("MemAvailable", 0)
	out["mem_total"] = total
	out["mem_used"] = total - avail
	usage = shutil.disk_usage("/")
	out["disk_total"] = usage.total
	out["disk_used"] = usage.used
	with open("/proc/uptime") as fh:
		out["uptime_seconds"] = int(float(fh.read().split()[0]))
	out["load"] = list(os.getloadavg())
	print("THINKNXG_METRICS " + json.dumps(out))


main()
