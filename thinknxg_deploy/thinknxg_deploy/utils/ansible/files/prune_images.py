#!/usr/bin/env python3
"""Remove tagged Docker images that nothing needs.

An image is removed only when ALL of these hold:
  * no container (running or stopped) uses it,
  * none of its tags is in the protected list (images the manager knows a site, an upgrade, a
    rollback or a version default depends on),
  * it was created more than N days ago.

Usage: prune_images.py <base64 json {"protected": [...], "days": 7, "dry_run": false}>
Prints: THINKNXG_IMAGES {json}
"""

import base64
import datetime as dt
import json
import subprocess
import sys


def run(args, timeout=300):
	try:
		return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
	except (OSError, subprocess.SubprocessError):
		return subprocess.CompletedProcess(args, 1, "", "")


def normalise(ref):
	"""docker.io/library/x:1 and x:1 are the same image."""
	ref = ref.strip()
	for prefix in ("docker.io/library/", "docker.io/", "index.docker.io/"):
		if ref.startswith(prefix):
			return ref[len(prefix) :]
	return ref


def parse_created(text, fallback):
	try:
		return dt.datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")
	except (ValueError, TypeError):
		return fallback


def select_removable(images, used_ids, protected, now, days):
	"""images: [{id, created(datetime), size, tags[list]}] -> (to_remove tags, skipped counts)."""
	protected = {normalise(p) for p in protected}
	remove, skipped = [], {"in_use": 0, "protected": 0, "recent": 0}
	for img in images:
		tags = [t for t in img["tags"] if t and "<none>" not in t]
		if not tags:
			continue  # untagged images are handled by `docker image prune`
		if img["id"] in used_ids:
			skipped["in_use"] += 1
		elif any(normalise(t) in protected for t in tags):
			skipped["protected"] += 1
		elif (now - img["created"]).days < days:
			skipped["recent"] += 1
		else:
			remove.append({"tags": tags, "size": img["size"]})
	return remove, skipped


def collect():
	ids = [i for i in run(["docker", "images", "-q", "--no-trunc"]).stdout.split() if i]
	images = []
	if ids:
		fmt = "{{.Id}}\t{{.Created}}\t{{.Size}}\t{{json .RepoTags}}"
		for line in run(
			["docker", "image", "inspect", "--format", fmt, *sorted(set(ids))]
		).stdout.splitlines():
			p = line.split("\t")
			if len(p) < 4:
				continue
			try:
				tags = json.loads(p[3]) or []
			except ValueError:
				tags = []
			images.append(
				{
					"id": p[0],
					"created": parse_created(p[1], dt.datetime.utcnow()),
					"size": int(p[2] or 0),
					"tags": tags,
				}
			)
	used = set()
	cids = run(["docker", "ps", "-aq"]).stdout.split()
	if cids:
		used = set(run(["docker", "inspect", "--format", "{{.Image}}", *cids]).stdout.split())
	return images, used


def main():
	if run(["docker", "info"]).returncode != 0:
		sys.exit("Docker is not reachable.")
	payload = json.loads(base64.b64decode(sys.argv[1]))
	days = max(0, int(payload.get("days", 7)))
	images, used = collect()
	remove, skipped = select_removable(
		images, used, payload.get("protected") or [], dt.datetime.utcnow(), days
	)
	removed, freed = [], 0
	for item in remove:
		if payload.get("dry_run"):
			removed.extend(item["tags"])
			freed += item["size"]
			continue
		ok = True
		for tag in item["tags"]:
			ok = run(["docker", "rmi", tag]).returncode == 0 and ok  # fails safely if in use
			if ok:
				removed.append(tag)
		if ok:
			freed += item["size"]
	print(
		"THINKNXG_IMAGES "
		+ json.dumps(
			{
				"removed": removed,
				"freed_estimate": freed,
				"skipped": skipped,
				"dry_run": bool(payload.get("dry_run")),
			}
		)
	)


if __name__ == "__main__":
	main()
