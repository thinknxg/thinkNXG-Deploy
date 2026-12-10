#!/usr/bin/env python3
"""Incremental upgrade step, run in the builder of Containerfile.incremental.

The bench comes from the site's current image: apps have no .git folders and
the compiled assets live in <bench>/assets. Only the apps named on the command
line (plus apps that apps.json adds and the previous image does not have) are
fetched again; the framework, every other app and their compiled assets stay
exactly as they are in the current image.

Steps:
	1. check the previous image can be reused (build manifest present, Python
	   environment still runs with this builder's interpreter);
	2. clone each changed app at its branch / tag (and commit when pinned) and
	   swap it in place of the old copy;
	3. reinstall the requirements of those apps only and compile only their
	   assets (esbuild merges assets.json, so other apps keep theirs);
	4. update thinknxg-build.json and write thinknxg-delta.json, which tells
	   the final image stage what to copy.

Any problem exits with status 3 and a one-line reason; the controller then
falls back to a full build.

Arguments: <apps.json> <bench path> <changed packages, comma separated> [ssh bundle]
Only the standard library is used.
"""

import json
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from stack_manifest import alias_map, clean, display_url, git, pin, version_of

FALLBACK = 3


def give_up(reason):
	print(f"THINKNXG_INCREMENTAL_UNSUPPORTED {reason}", flush=True)
	raise SystemExit(FALLBACK)


def key(url, aliases):
	return clean(display_url(clean(url), aliases)).lower()


def run(cmd, cwd):
	print("+ " + " ".join(cmd), flush=True)
	subprocess.run(cmd, cwd=cwd, check=True)


def env_snapshot(bench):
	"""{relative path: (size, mtime) for files and links, "dir" for folders}
	of everything in the Python env. Folders are tracked so that a package
	folder that disappears (an old *.dist-info) is removed, not left empty."""
	env = os.path.join(bench, "env")
	snapshot = {}
	for root, dirs, files in os.walk(env):
		for name in dirs + files:
			path = os.path.join(root, name)
			if os.path.isdir(path) and not os.path.islink(path):
				snapshot[os.path.relpath(path, bench)] = "dir"
				continue
			st = os.lstat(path)
			snapshot[os.path.relpath(path, bench)] = (st.st_size, st.st_mtime_ns)
	return snapshot


def write_env_delta(bench, before):
	"""Stage only the env files that changed, so the new image gets a small
	layer instead of a full copy of the environment."""
	after = env_snapshot(bench)
	changed = sorted(p for p, meta in after.items() if before.get(p) != meta)
	removed_all = sorted(p for p in before if p not in after)
	removed = [p for p in removed_all if os.path.dirname(p) not in removed_all]
	staging = os.path.join(bench, ".thinknxg-env-delta")
	shutil.rmtree(staging, ignore_errors=True)
	os.makedirs(staging)
	for rel in changed:
		target = os.path.join(staging, rel)
		if after[rel] == "dir":
			os.makedirs(target, exist_ok=True)
			continue
		os.makedirs(os.path.dirname(target), exist_ok=True)
		shutil.copy2(os.path.join(bench, rel), target, follow_symlinks=False)
	with open(os.path.join(bench, "thinknxg-env-removed.txt"), "w") as fh:
		fh.write("".join(f"{p}\n" for p in removed))
	return {"changed": len(changed), "removed": len(removed)}


def find_package(repo_dir):
	candidates = [
		d
		for d in sorted(os.listdir(repo_dir))
		if not d.startswith(".") and os.path.isfile(os.path.join(repo_dir, d, "hooks.py"))
	]
	return candidates[0] if len(candidates) == 1 else None


def clone(entry, dest):
	args = ["git", "clone", "--quiet", "--depth", "1", "--origin", "upstream"]
	if entry.get("branch"):
		args += ["--branch", entry["branch"]]
	subprocess.run([*args, entry["url"], dest], check=True)
	if entry.get("commit") and not git(dest, "rev-parse", "HEAD").startswith(entry["commit"]):
		pin(dest, entry["commit"])


def main():
	apps_json, bench, changed_arg = sys.argv[1], sys.argv[2], sys.argv[3]
	aliases = alias_map(sys.argv[4] if len(sys.argv) > 4 else "")
	changed = [p.strip() for p in changed_arg.split(",") if p.strip()]

	manifest_path = os.path.join(bench, "thinknxg-build.json")
	if not os.path.exists(manifest_path):
		give_up("the current image has no build manifest")
	with open(manifest_path) as fh:
		previous = {app["app"]: app for app in json.load(fh).get("apps", [])}

	python = os.path.join(bench, "env", "bin", "python")
	if subprocess.run([python, "-c", "import frappe"], capture_output=True).returncode != 0:
		give_up("the Python environment of the current image does not run with this builder")

	entries = []
	if os.path.exists(apps_json) and os.path.getsize(apps_json):
		with open(apps_json) as fh:
			entries = json.load(fh)
	by_key = {key(e["url"], aliases): e for e in entries}
	previous_keys = {key(app["repo_url"], aliases) for app in previous.values() if app.get("repo_url")}

	work = []  # (entry, package or None for a new app)
	for package in changed:
		if package == "frappe":
			give_up("framework upgrades need a full build")
		if package not in previous:
			continue  # new apps are found from apps.json below
		entry = by_key.get(key(previous[package].get("repo_url") or "", aliases))
		if not entry:
			give_up(f"apps.json has no source for {package}")
		work.append((entry, package))
	for entry_key, entry in by_key.items():
		if entry_key not in previous_keys:
			work.append((entry, None))
	if not work:
		give_up("no app changes to apply")

	# bench build writes into sites/assets; the image keeps them in ./assets.
	# shutil.move, not os.rename: a folder from an earlier image layer cannot be
	# renamed on overlayfs (EXDEV), it has to be copied.
	sites_assets = os.path.join(bench, "sites", "assets")
	image_assets = os.path.join(bench, "assets")
	if os.path.isdir(image_assets) and not os.path.lexists(sites_assets):
		shutil.move(image_assets, sites_assets)

	env_before = env_snapshot(bench)
	apps_dir = os.path.join(bench, "apps")
	incoming = os.path.join(apps_dir, ".thinknxg-incoming")
	shutil.rmtree(incoming, ignore_errors=True)
	os.makedirs(incoming)
	updated, added = [], []
	for idx, (entry, package) in enumerate(work):
		dest = os.path.join(incoming, str(idx))
		clone(entry, dest)
		found = find_package(dest)
		if package and found != package:
			give_up(f"the new source of {package} does not contain that app")
		if not found:
			give_up(f"could not find the app inside {clean(entry['url'])}")
		target = os.path.join(apps_dir, found)
		if package is None and os.path.exists(target):
			give_up(f"{found} is already in the image under another source")
		shutil.rmtree(target, ignore_errors=True)
		shutil.move(dest, target)
		(updated if package else added).append(found)
		print(f"Updated {found} to {git(target, 'rev-parse', 'HEAD')[:12]}", flush=True)
	shutil.rmtree(incoming, ignore_errors=True)

	if added:
		apps_txt = os.path.join(bench, "sites", "apps.txt")
		with open(apps_txt) as fh:
			names = [line.strip() for line in fh if line.strip()]
		with open(apps_txt, "w") as fh:
			fh.write("\n".join(names + [a for a in added if a not in names]) + "\n")

	packages = updated + added
	run(["bench", "setup", "requirements", *packages], bench)
	if os.environ.get("THINKNXG_SKIP_BUILD") != "1":
		run(["bench", "build", "--apps", ",".join(packages)], bench)

	for package in packages:
		app_dir = os.path.join(apps_dir, package)
		url = clean(git(app_dir, "remote", "get-url", "upstream", check=False))
		entry = next((e for e, _p in work if key(e["url"], aliases) == key(url, aliases)), {})
		previous[package] = {
			"app": package,
			"repo_url": display_url(url, aliases),
			"branch": git(app_dir, "rev-parse", "--abbrev-ref", "HEAD", check=False),
			"commit": git(app_dir, "rev-parse", "HEAD"),
			"version": version_of(app_dir, package),
			"pinned": bool(entry.get("commit")),
		}
	manifest = {"apps": [previous[name] for name in sorted(previous)]}
	with open(manifest_path, "w") as fh:
		json.dump(manifest, fh, indent=2)

	env_delta = write_env_delta(bench, env_before)
	delta = {
		"apps": packages,
		"env_changed": bool(env_delta["changed"] or env_delta["removed"]),
		"env": env_delta,
	}
	with open(os.path.join(bench, "thinknxg-delta.json"), "w") as fh:
		json.dump(delta, fh)
	with open(os.path.join(bench, "thinknxg-delta-apps.txt"), "w") as fh:
		fh.write("\n".join(packages) + "\n")
	print(json.dumps({"delta": delta, **manifest}))


if __name__ == "__main__":
	main()
