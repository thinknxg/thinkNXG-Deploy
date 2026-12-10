#!/usr/bin/env python3
"""Runs inside the image builder after `bench init`.

1. Pins apps (and optionally the framework) to an exact commit when apps.json
   entries carry a "commit" key and reinstalls the requirements of the apps
   that moved. Then compiles all assets once (the image runs
   `bench init --skip-assets`; THINKNXG_SKIP_BUILD=1 skips this, for tests).
2. Writes thinknxg-build.json with the repository (credentials removed),
   branch, commit and version of every app in the bench.

Only the standard library is used.
Arguments: <apps.json> <bench path> [framework commit] [ssh bundle]
The ssh bundle (optional) maps build-only host aliases back to the real
repository URLs for the manifest.
"""

import json
import os
import re
import subprocess
import sys

CRED = re.compile(r"(https?://)[^/@\s]+@")
SHA = re.compile(r"^[0-9a-f]{7,64}$")


def git(app_dir, *args, check=True):
	return subprocess.run(
		["git", "-C", app_dir, *args], check=check, capture_output=True, text=True
	).stdout.strip()


def clean(url):
	url = CRED.sub(r"\1", url or "").rstrip("/")
	return url[:-4] if url.endswith(".git") else url


def remote_of(app_dir):
	# bench clones with `--origin upstream`; fall back to whatever remote exists.
	remotes = git(app_dir, "remote", check=False).split()
	for name in ("upstream", "origin"):
		if name in remotes:
			return name
	return remotes[0] if remotes else "origin"


def pin(app_dir, commit):
	if not SHA.match(commit):
		raise SystemExit(f"Invalid commit '{commit}' for {os.path.basename(app_dir)}")
	git(app_dir, "fetch", "--quiet", "--depth", "1", remote_of(app_dir), commit)
	git(app_dir, "checkout", "--quiet", "--detach", commit)
	print(f"Pinned {os.path.basename(app_dir)} to {commit}")


def version_of(app_dir, package):
	init = os.path.join(app_dir, package, "__init__.py")
	if os.path.exists(init):
		match = re.search(r"""^__version__\s*=\s*["']([^"']+)["']""", open(init).read(), re.M)
		if match:
			return match.group(1)
	return None


def alias_map(bundle_path):
	"""{alias host: real repository URL} from the ssh bundle."""
	if not bundle_path or not os.path.exists(bundle_path) or not os.path.getsize(bundle_path):
		return {}
	with open(bundle_path) as fh:
		return {h["alias"]: h.get("display_url") or "" for h in json.load(fh).get("hosts", [])}


def display_url(url, aliases):
	match = re.match(r"^ssh://[^@/]+@([^/:]+)", url)
	if match and aliases.get(match.group(1)):
		return aliases[match.group(1)]
	return url


def main():
	apps_json, bench = sys.argv[1], sys.argv[2]
	framework_commit = sys.argv[3] if len(sys.argv) > 3 else ""
	aliases = alias_map(sys.argv[4] if len(sys.argv) > 4 else "")
	skip_build = os.environ.get("THINKNXG_SKIP_BUILD") == "1"
	entries = []
	if os.path.exists(apps_json) and os.path.getsize(apps_json):
		with open(apps_json) as fh:
			entries = json.load(fh)
	pins = {clean(e["url"]): e["commit"] for e in entries if e.get("commit")}

	apps_dir = os.path.join(bench, "apps")
	changed = []
	manifest = []
	for package in sorted(os.listdir(apps_dir)):
		app_dir = os.path.join(apps_dir, package)
		if not os.path.isdir(os.path.join(app_dir, ".git")):
			continue
		url = clean(git(app_dir, "remote", "get-url", remote_of(app_dir), check=False))
		target = framework_commit if package == "frappe" and framework_commit else pins.get(url)
		if target and not git(app_dir, "rev-parse", "HEAD").startswith(target):
			pin(app_dir, target)
			changed.append(package)
		manifest.append(
			{
				"app": package,
				"repo_url": display_url(url, aliases),
				"branch": git(app_dir, "rev-parse", "--abbrev-ref", "HEAD", check=False),
				"commit": git(app_dir, "rev-parse", "HEAD"),
				"version": version_of(app_dir, package),
				"pinned": bool(target),
			}
		)

	if changed:
		# Only the apps whose code moved need their dependencies reinstalled.
		subprocess.run(["bench", "setup", "requirements", *changed], cwd=bench, check=True)
	if not skip_build:
		# The image is built with `bench init --skip-assets`; compile once here,
		# after pinning, so the assets match the code that ships.
		subprocess.run(["bench", "build"], cwd=bench, check=True)

	with open(os.path.join(bench, "thinknxg-build.json"), "w") as fh:
		json.dump({"apps": manifest}, fh, indent=2)
	print(json.dumps({"apps": manifest}))


if __name__ == "__main__":
	main()
