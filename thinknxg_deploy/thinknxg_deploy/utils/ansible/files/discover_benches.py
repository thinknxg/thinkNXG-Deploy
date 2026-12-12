#!/usr/bin/env python3
"""Find thinkNXG / Frappe benches on a server and report their sites and apps.

Run on the server (as root) by playbooks/discover_benches.yml. Read only: it
never changes a bench, a container or a site. Finds:

* benches installed directly (``bench init``) under the usual folders;
* benches running in Docker (frappe_docker, thinkNXG Deploy or any image with
  a bench), one per Compose project or stand-alone container.

For each bench it reports the apps on the bench (version, branch, commit,
repository) and its sites, and asks each site which apps are installed on it
(best effort: this needs the site's database to be up).

Never reported: passwords, keys, site_config.json values, or credentials in
repository URLs (they are removed).

Prints one line: THINKNXG_DISCOVERY <json>. Only the standard library is used,
so it runs with any python3 (3.8 or later) on the host or in a container.
"""

import json
import os
import re
import shutil
import subprocess
import sys

MARKER = "THINKNXG_DISCOVERY"
SEARCH_ROOTS = ("/home", "/opt", "/srv", "/root", "/var/www", "/usr/local")
MAX_DEPTH = 4
SKIP_DIRS = {"node_modules", ".git", ".cache", "__pycache__", "env", "venv", ".local", "snap", "proc"}
CONTAINER_BENCHES = ("/home/frappe/frappe-bench", "/home/frappe/bench", "/workspace/frappe-bench")
SERVICE_PREFERENCE = ("backend", "frappe", "web", "app")
COMMAND_TIMEOUT = 60
VERSION_RE = re.compile(r"""^__version__\s*=\s*["']([^"']+)["']""", re.M)
CREDENTIALS_RE = re.compile(r"^(?P<scheme>[a-z][a-z0-9+.-]*://)[^/@\s]*@", re.I)


def clean_url(url):
	"""Repository URL without user name, password or token."""
	url = (url or "").strip()
	url = CREDENTIALS_RE.sub(lambda m: m.group("scheme"), url)
	return url[:-4] if url.endswith(".git") else url


def run(cmd, cwd=None, timeout=COMMAND_TIMEOUT, stdin=None):
	try:
		proc = subprocess.run(
			cmd,
			cwd=cwd,
			input=stdin,
			capture_output=True,
			timeout=timeout,
			text=True,
		)
	except (OSError, subprocess.TimeoutExpired) as exc:
		return 1, "", str(exc)
	return proc.returncode, proc.stdout, proc.stderr


def git(path, *args):
	rc, out, _err = run(["git", "-c", "safe.directory=*", "-C", path, *args], timeout=15)
	return out.strip() if rc == 0 else ""


def is_bench(path):
	return os.path.isfile(os.path.join(path, "sites", "apps.txt")) and os.path.isdir(
		os.path.join(path, "apps", "frappe")
	)


def app_version(app_dir, package):
	for rel in (os.path.join(package, "__init__.py"), "__init__.py"):
		try:
			with open(os.path.join(app_dir, rel), encoding="utf-8", errors="replace") as fh:
				match = VERSION_RE.search(fh.read())
		except OSError:
			continue
		if match:
			return match.group(1)
	return ""


def read_app(bench, package):
	app_dir = os.path.join(bench, "apps", package)
	info = {
		"app": package,
		"version": app_version(app_dir, package),
		"branch": "",
		"commit": "",
		"repo_url": "",
	}
	if os.path.isdir(os.path.join(app_dir, ".git")):
		branch = git(app_dir, "rev-parse", "--abbrev-ref", "HEAD")
		info["branch"] = "" if branch == "HEAD" else branch
		info["commit"] = git(app_dir, "rev-parse", "HEAD")
		remotes = git(app_dir, "remote").split()
		for remote in ("upstream", "origin", *remotes):
			if remote in remotes:
				info["repo_url"] = clean_url(git(app_dir, "remote", "get-url", remote))
				break
	return info


def read_manifest(bench):
	"""Build manifest of thinkNXG Deploy images (commit / branch / repository)."""
	try:
		with open(os.path.join(bench, "thinknxg-build.json")) as fh:
			return {a["app"]: a for a in json.load(fh).get("apps", []) if a.get("app")}
	except (OSError, ValueError, AttributeError, TypeError, KeyError):
		return {}


def list_sites(bench):
	sites_dir = os.path.join(bench, "sites")
	try:
		names = sorted(os.listdir(sites_dir))
	except OSError:
		return []
	return [
		name
		for name in names
		if name != "assets" and os.path.isfile(os.path.join(sites_dir, name, "site_config.json"))
	]


def site_apps(bench, site, run_as=None):
	"""Apps installed on a site, or None when the site cannot be asked."""
	python = os.path.join(bench, "env", "bin", "python")
	if not os.path.exists(python):
		return None
	cmd = [
		python,
		"-m",
		"frappe.utils.bench_helper",
		"frappe",
		"--site",
		site,
		"list-apps",
		"--format",
		"json",
	]
	if run_as and shutil.which("runuser"):
		cmd = ["runuser", "-u", run_as, "--", *cmd]
	rc, out, _err = run(cmd, cwd=os.path.join(bench, "sites"))
	if rc != 0:
		return None
	return parse_site_apps(out, site)


def parse_site_apps(out, site):
	"""`list-apps --format json` prints an indented JSON object, possibly after
	other output; read it from the last line that opens an object."""
	lines = (out or "").splitlines()
	for idx in range(len(lines) - 1, -1, -1):
		if not lines[idx].startswith("{"):
			continue
		try:
			data = json.loads("\n".join(lines[idx:]))
		except ValueError:
			continue
		if isinstance(data, dict) and isinstance(data.get(site), list):
			return data[site]
	return None


def read_bench(bench, run_as=None, ask_sites=True):
	try:
		with open(os.path.join(bench, "sites", "apps.txt")) as fh:
			packages = [line.strip() for line in fh if line.strip()]
	except OSError:
		packages = []
	if "frappe" not in packages:
		packages.insert(0, "frappe")
	manifest = read_manifest(bench)
	apps = []
	for package in packages:
		info = read_app(bench, package)
		built = manifest.get(package) or {}
		for field in ("branch", "commit", "repo_url"):
			if not info[field] and built.get(field) and built[field] != "HEAD":
				info[field] = clean_url(built[field]) if field == "repo_url" else built[field]
		if not info["version"] and built.get("version"):
			info["version"] = built["version"]
		apps.append(info)
	sites = []
	for site in list_sites(bench):
		installed = site_apps(bench, site, run_as) if ask_sites else None
		sites.append({"site": site, "apps": installed})
	framework = next((a["version"] for a in apps if a["app"] == "frappe"), "")
	return {"bench_path": bench, "framework_version": framework, "apps": apps, "sites": sites}


# --------------------------------------------------------------------------
# Benches installed directly on the server
# --------------------------------------------------------------------------


def find_host_benches(roots=SEARCH_ROOTS, max_depth=MAX_DEPTH):
	found = []
	for root in roots:
		if not os.path.isdir(root):
			continue
		base_depth = root.rstrip("/").count("/")
		for current, dirs, _files in os.walk(root):
			if is_bench(current):
				found.append(current)
				dirs[:] = []
				continue
			if current.count("/") - base_depth >= max_depth:
				dirs[:] = []
				continue
			dirs[:] = sorted(
				d for d in dirs if d not in SKIP_DIRS and not os.path.islink(os.path.join(current, d))
			)
	return sorted(set(found))


def owner_of(path):
	try:
		import pwd

		return pwd.getpwuid(os.stat(path).st_uid).pw_name
	except (ImportError, KeyError, OSError):
		return None


def host_bench_running(bench):
	"""Processes of this bench (gunicorn / workers) are running."""
	rc, out, _err = run(["ps", "-eo", "args"], timeout=10)
	if rc != 0:
		return None
	marker = os.path.join(bench, "env", "bin")
	return any(marker in line for line in out.splitlines())


def discover_host(roots=SEARCH_ROOTS):
	benches = []
	for path in find_host_benches(roots):
		owner = owner_of(path)
		info = read_bench(path, run_as=owner if owner and owner != "root" else None)
		info.update(
			{
				"deployment": "Bench",
				"key": f"bench:{path}",
				"owner": owner or "",
				"running": host_bench_running(path),
			}
		)
		benches.append(info)
	return benches


# --------------------------------------------------------------------------
# Benches running in Docker
# --------------------------------------------------------------------------


def docker_containers():
	if not shutil.which("docker"):
		return []
	rc, out, _err = run(["docker", "ps", "-aq", "--no-trunc"], timeout=30)
	if rc != 0 or not out.strip():
		return []
	rc, out, _err = run(["docker", "inspect", *out.split()], timeout=60)
	if rc != 0:
		return []
	try:
		return json.loads(out)
	except ValueError:
		return []


def container_bench(container_id, workdir):
	candidates = [workdir] if workdir and workdir not in CONTAINER_BENCHES else []
	for path in [*candidates, *CONTAINER_BENCHES]:
		if not path:
			continue
		rc, _out, _err = run(
			["docker", "exec", container_id, "test", "-f", f"{path}/sites/apps.txt"], timeout=15
		)
		if rc == 0:
			return path
	return None


def pick_containers(containers):
	"""One container per Compose project (preferring the backend service),
	plus every stand-alone container."""
	groups = {}
	for c in containers:
		labels = (c.get("Config") or {}).get("Labels") or {}
		project = labels.get("com.docker.compose.project")
		key = f"compose:{project}" if project else f"container:{c.get('Name', '').lstrip('/')}"
		groups.setdefault(key, []).append(c)

	def rank(c):
		service = ((c.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.service", "")
		for idx, preferred in enumerate(SERVICE_PREFERENCE):
			if service == preferred:
				return (idx, service)
		return (len(SERVICE_PREFERENCE), service)

	return {key: sorted(members, key=rank) for key, members in sorted(groups.items())}


def _looks_like_bench(container):
	"""Stopped container that ran a bench (frappe_docker / thinkNXG images)."""
	config = container.get("Config") or {}
	text = " ".join([config.get("Image") or "", config.get("WorkingDir") or "", *(config.get("Cmd") or [])])
	return "frappe" in text.lower() or "bench" in text.lower() or "thinknxg" in text.lower()


def discover_docker(script_source):
	benches = []
	for key, everyone in pick_containers(docker_containers()).items():
		members = [c for c in everyone if (c.get("State") or {}).get("Running")]
		if not members:
			# Stopped: a bench cannot be read from a stopped container. Report the
			# project so imported sites on it show as stopped, not missing.
			labels = (everyone[0].get("Config") or {}).get("Labels") or {}
			if labels.get("com.docker.compose.project") and any(_looks_like_bench(c) for c in everyone):
				benches.append(
					{
						"deployment": "Docker",
						"key": key,
						"compose_project": labels.get("com.docker.compose.project", ""),
						"running": False,
						"apps": [],
						"sites": [],
						"error": "The containers are stopped; start them and scan again to read their sites.",
					}
				)
			continue
		for container in members:
			cid = container["Id"]
			config = container.get("Config") or {}
			bench = container_bench(cid, config.get("WorkingDir") or "")
			if not bench:
				continue
			info, out, err = None, "", ""
			for python in ("python3", f"{bench}/env/bin/python"):
				rc, out, err = run(
					["docker", "exec", "-i", cid, python, "-", "--inside", bench],
					stdin=script_source,
					timeout=COMMAND_TIMEOUT * 5,
				)
				info = parse_output(out) if rc == 0 else None
				if info:
					break
			if not info:
				info = {"bench_path": bench, "apps": [], "sites": [], "error": (err or out).strip()[-300:]}
			labels = config.get("Labels") or {}
			info.update(
				{
					"deployment": "Docker",
					"key": key,
					"compose_project": labels.get("com.docker.compose.project", ""),
					"compose_dir": labels.get("com.docker.compose.project.working_dir", ""),
					"container": container.get("Name", "").lstrip("/"),
					"docker_image": config.get("Image", ""),
					"running": (container.get("State") or {}).get("Running", False),
					"managed_by_thinknxg": "io.thinknxg.build-id" in labels
					or bool(info.get("thinknxg_manifest")),
				}
			)
			benches.append(info)
			break  # one bench per project
	return benches


def parse_output(text):
	for line in reversed((text or "").splitlines()):
		if line.startswith(MARKER + " "):
			try:
				return json.loads(line[len(MARKER) + 1 :])
			except ValueError:
				return None
	return None


def main(argv):
	if len(argv) >= 3 and argv[1] == "--inside":
		bench = argv[2]
		info = read_bench(bench)
		info["thinknxg_manifest"] = bool(read_manifest(bench))
		print(MARKER + " " + json.dumps(info))
		return 0
	try:
		with open(os.path.abspath(__file__), encoding="utf-8") as fh:
			source = fh.read()
	except OSError:
		source = ""
	result = {"benches": discover_host() + (discover_docker(source) if source else [])}
	print(MARKER + " " + json.dumps(result))
	return 0


if __name__ == "__main__":
	sys.exit(main(sys.argv))
