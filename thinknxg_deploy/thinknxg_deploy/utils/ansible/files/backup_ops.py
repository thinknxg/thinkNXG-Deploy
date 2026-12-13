#!/usr/bin/env python3
"""Host-side helper for thinkNXG site backups. Standard library only (Python 3.6+).

Runs on the hosting server, never on the Deploy manager. It has no storage
credentials: uploads and downloads use short-lived signed URLs that the manager
prepares, so a compromised host cannot read or list the bucket.

Every sub-command prints one line:  THINKNXG_BACKUP_OPS {json}
and exits non-zero on failure ({"ok": false, "error": "..."}).
"""

import argparse
import glob
import gzip
import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
import time
import urllib.error
import urllib.request

MARK = "THINKNXG_BACKUP_OPS"
ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}$")
FILES = {
	"database": "database.sql.gz",
	"public": "public-files.tar.gz",
	"private": "private-files.tar.gz",
}
CONFIG_FILE = "site_config_backup.json"
CHUNK = 1024 * 1024


class OpsError(Exception):
	pass


def emit(obj):
	print("%s %s" % (MARK, json.dumps(obj, sort_keys=True)))
	sys.stdout.flush()


def sha256_file(path):
	h = hashlib.sha256()
	with open(path, "rb") as fh:
		for chunk in iter(lambda: fh.read(CHUNK), b""):
			h.update(chunk)
	return h.hexdigest()


def gzip_test(path):
	"""Read the whole gzip stream so a truncated or corrupt file raises."""
	try:
		with gzip.open(path, "rb") as fh:
			while fh.read(CHUNK):
				pass
	except (OSError, EOFError) as exc:
		raise OpsError("%s is not a valid gzip file: %s" % (os.path.basename(path), exc))


def _norm_parts(name):
	return [p for p in name.split("/") if p not in ("", ".")]


def tar_scan(path, site, kind):
	"""Check an archive is safe to extract and find where the site folder starts.

	Returns {"strip": N, "members": n}. N is the number of leading path
	components to drop so the archive's <site>/<kind>/files lands in the sites
	folder. Raises OpsError for absolute paths, "..", links that leave the
	archive, device files, or anything outside <site>/<kind>/files.
	"""
	strip = None
	count = 0
	try:
		tf = tarfile.open(path, "r:gz")
	except (tarfile.TarError, OSError, EOFError) as exc:
		raise OpsError("%s is not a valid archive: %s" % (os.path.basename(path), exc))
	with tf:
		try:
			for m in tf:
				count += 1
				if m.name.startswith("/"):
					raise OpsError("archive contains an absolute path: %s" % m.name[:80])
				parts = _norm_parts(m.name)
				if ".." in parts:
					raise OpsError("archive contains a path with '..': %s" % m.name[:80])
				if not (m.isfile() or m.isdir() or m.issym()):
					raise OpsError(
						"archive contains a link or special file that is not allowed: %s" % m.name[:80]
					)
				anchor = None
				for i in range(len(parts) - 2):
					if parts[i] == site and parts[i + 1] == kind and parts[i + 2] == "files":
						anchor = i
						break
				if anchor is None:
					# Parent folders of the anchor are fine; nothing else is.
					if m.isdir() and _is_prefix_of_anchor(parts, site, kind):
						continue
					raise OpsError(
						"archive contains a path outside %s/%s/files: %s" % (site, kind, m.name[:80])
					)
				if strip is None:
					strip = anchor
				elif strip != anchor:
					raise OpsError("archive paths are not consistent")
				if m.issym():
					target = m.linkname
					if target.startswith("/"):
						raise OpsError("archive contains an absolute symlink: %s" % m.name[:80])
					base = parts[anchor:-1]
					for seg in _norm_parts(target):
						if seg == "..":
							if len(base) <= 3:
								raise OpsError(
									"archive contains a symlink that leaves the files folder: %s"
									% m.name[:80]
								)
							base.pop()
						else:
							base.append(seg)
		except (tarfile.TarError, OSError, EOFError) as exc:
			raise OpsError("%s is damaged: %s" % (os.path.basename(path), exc))
	return {"strip": strip if strip is not None else 0, "members": count}


def _is_prefix_of_anchor(parts, site, kind):
	want = [site, kind, "files"]
	# An ancestor folder of the anchor: any leading folders, then a prefix of [site, kind].
	for i in range(len(parts) + 1):
		tail = parts[i:]
		if tail == want[: len(tail)]:
			return True
	return False


def check_component(directory, key, entry, site=None):
	path = os.path.join(directory, entry["file"])
	if not os.path.isfile(path):
		raise OpsError("%s is missing" % entry["file"])
	if os.path.getsize(path) != entry["size"]:
		raise OpsError("%s has the wrong size" % entry["file"])
	if sha256_file(path) != entry["sha256"]:
		raise OpsError("%s checksum does not match" % entry["file"])
	gzip_test(path)
	if key in ("public", "private") and site:
		tar_scan(path, site, key)


def cmd_collect(a):
	src, root, bid, site = a.src, a.root, a.id, a.site
	if not ID_RE.match(bid):
		raise OpsError("invalid backup id")
	partial = os.path.join(root, bid + ".partial")
	final = os.path.join(root, bid)
	if os.path.exists(final):
		raise OpsError("backup %s already exists" % bid)
	os.makedirs(root, mode=0o700, exist_ok=True)
	if os.path.exists(partial):
		shutil.rmtree(partial)
	os.mkdir(partial, 0o700)
	try:
		picked = {}
		for path in sorted(glob.glob(os.path.join(src, "*"))):
			base = os.path.basename(path)
			if base.endswith(("-database.sql.gz", "-database.sql")):
				picked["database"] = path
			elif "-private-files." in base:
				picked["private"] = path
			elif "-files." in base and base.endswith((".tgz", ".tar", ".tar.gz")):
				picked["public"] = path
			elif base.endswith("site_config_backup.json"):
				picked["config"] = path
		if "database" not in picked:
			raise OpsError("bench did not produce a database backup")
		components = {}
		for key, path in picked.items():
			if key == "config":
				dest = os.path.join(partial, CONFIG_FILE)
				shutil.move(path, dest)
				os.chmod(dest, 0o600)
				continue
			dest = os.path.join(partial, FILES[key])
			if path.endswith((".gz", ".tgz")):
				shutil.move(path, dest)
			else:  # plain .sql or .tar: compress it
				with open(path, "rb") as fin, gzip.open(dest, "wb", compresslevel=6) as fout:
					shutil.copyfileobj(fin, fout, CHUNK)
				os.remove(path)
			os.chmod(dest, 0o600)
		for key, name in FILES.items():
			dest = os.path.join(partial, name)
			if not os.path.isfile(dest):
				continue
			if a.verify:
				gzip_test(dest)
				if key in ("public", "private"):
					tar_scan(dest, site, key)
			components[key] = {
				"file": name,
				"size": os.path.getsize(dest),
				"sha256": sha256_file(dest),
			}
		manifest = {
			"id": bid,
			"site": site,
			"created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
			"compression": "gzip",
			"verified": bool(a.verify),
			"components": components,
		}
		mpath = os.path.join(partial, "manifest.json")
		with open(mpath, "w") as fh:
			json.dump(manifest, fh, indent=1, sort_keys=True)
			fh.flush()
			os.fsync(fh.fileno())
		os.chmod(mpath, 0o600)
		os.rename(partial, final)
	except BaseException:
		shutil.rmtree(partial, ignore_errors=True)
		raise
	emit(
		{
			"ok": True,
			"id": bid,
			"dir": final,
			"verified": bool(a.verify),
			"components": components,
			"total_size": sum(c["size"] for c in components.values()),
		}
	)


def load_manifest(directory):
	try:
		with open(os.path.join(directory, "manifest.json")) as fh:
			return json.load(fh)
	except (OSError, ValueError) as exc:
		raise OpsError("manifest.json is missing or unreadable: %s" % exc)


def cmd_verify(a):
	manifest = load_manifest(a.dir)
	site = manifest.get("site")
	result = {}
	failed = False
	for key, entry in manifest.get("components", {}).items():
		try:
			check_component(a.dir, key, entry, site)
			result[key] = "ok"
		except OpsError as exc:
			result[key] = str(exc)
			failed = True
	emit({"ok": not failed, "components": result})
	if failed:
		sys.exit(1)


def _safe_backup_dir(root, bid):
	if not ID_RE.match(bid):
		raise OpsError("invalid backup id")
	root_real = os.path.realpath(root)
	path = os.path.realpath(os.path.join(root, bid))
	if os.path.dirname(path) != root_real:
		raise OpsError("backup path is outside the backup folder")
	return path


def cmd_delete(a):
	path = _safe_backup_dir(a.root, a.id)
	if not os.path.isdir(path):
		emit({"ok": True, "deleted": False, "reason": "not found"})
		return
	if not os.path.isfile(os.path.join(path, "manifest.json")):
		raise OpsError("refusing to delete a folder that is not a finished backup")
	shutil.rmtree(path)
	emit({"ok": True, "deleted": True})


def cmd_unstage(a):
	"""Remove one restore-staging folder (downloaded or temporary artifacts)."""
	if not re.match(r"^[A-Za-z0-9_-]{1,40}$", a.name):
		raise OpsError("invalid staging name")
	root_real = os.path.realpath(a.root)
	path = os.path.realpath(os.path.join(a.root, a.name))
	if os.path.dirname(path) != root_real:
		raise OpsError("staging path is outside the staging folder")
	existed = os.path.isdir(path)
	if existed:
		shutil.rmtree(path)
	emit({"ok": True, "removed": existed})


def cmd_clean_partials(a):
	cutoff = time.time() - a.older_than_hours * 3600
	removed = []
	if os.path.isdir(a.root):
		for name in sorted(os.listdir(a.root)):
			path = os.path.join(a.root, name)
			if name.endswith(".partial") and os.path.isdir(path) and os.path.getmtime(path) < cutoff:
				shutil.rmtree(path, ignore_errors=True)
				removed.append(name)
	emit({"ok": True, "removed": removed})


LEGACY_RE = re.compile(r"^[0-9]{14}$")


def cmd_prune_legacy(a):
	"""Delete the oldest older-style backup folders (<root>/<14 digits>), keeping the newest
	`keep` and every id in --protect. Only real directories with a 14-digit name are touched."""
	protect = {i for i in a.protect.split(",") if i}
	if any(not LEGACY_RE.match(i) for i in protect):
		raise OpsError("invalid protected backup id")
	if a.keep < 1:
		raise OpsError("keep must be at least 1")
	removed, freed, skipped = [], 0, []
	if os.path.isdir(a.root):
		names = sorted(
			(
				n
				for n in os.listdir(a.root)
				if LEGACY_RE.match(n)
				and os.path.isdir(os.path.join(a.root, n))
				and not os.path.islink(os.path.join(a.root, n))
			),
			reverse=True,
		)
		for name in names[a.keep :]:
			if name in protect:
				skipped.append(name)
				continue
			path = os.path.join(a.root, name)
			size = 0
			for dirpath, _dirs, files in os.walk(path):
				for f in files:
					try:
						size += os.lstat(os.path.join(dirpath, f)).st_size
					except OSError:
						pass
			shutil.rmtree(path, ignore_errors=True)
			if os.path.exists(path):
				skipped.append(name)
				continue
			removed.append(name)
			freed += size
	emit({"ok": True, "removed": removed, "skipped": skipped, "freed_bytes": freed})


def cmd_space(a):
	os.makedirs(a.path, mode=0o700, exist_ok=True)
	usage = shutil.disk_usage(a.path)
	emit({"ok": True, "free_mb": usage.free // (1024 * 1024), "total_mb": usage.total // (1024 * 1024)})


def cmd_tar_check(a):
	info = tar_scan(a.file, a.site, a.kind)
	emit({"ok": True, **info})


def _strip_query(text):
	return re.sub(r"https?://[^\s'\"]+", "<url>", str(text))


def _put_part(url, data, timeout, attempts=4):
	delay = 1
	last = None
	for i in range(attempts):
		try:
			req = urllib.request.Request(url, data=data, method="PUT")
			req.add_header("Content-Length", str(len(data)))
			req.add_header("Content-Type", "application/octet-stream")
			with urllib.request.urlopen(req, timeout=timeout) as resp:
				etag = resp.headers.get("ETag")
				if not etag:
					raise OpsError("the storage did not return an ETag for the part")
				return etag.strip('"')
		except urllib.error.HTTPError as exc:
			last = "HTTP %s" % exc.code
			if exc.code < 500 and exc.code != 429:
				raise OpsError("part upload refused: %s" % last)
		except (urllib.error.URLError, OSError) as exc:
			last = _strip_query(exc)
		if i < attempts - 1:
			time.sleep(delay)
			delay *= 3
	raise OpsError("part upload failed after %d attempts: %s" % (attempts, last))


def cmd_upload(a):
	with open(a.plan) as fh:
		plan = json.load(fh)
	started = time.time()
	timeout = int(plan.get("timeout", 300))
	etags = {}
	for key, spec in plan["components"].items():
		path = os.path.join(a.dir, FILES[key])
		size = os.path.getsize(path)
		part_size = int(spec["part_size"])
		etags[key] = []
		with open(path, "rb") as fh:
			for part in spec["parts"]:
				data = fh.read(part_size)
				if not data and size:
					raise OpsError("the file is shorter than planned")
				etags[key].append({"PartNumber": part["n"], "ETag": _put_part(part["url"], data, timeout)})
			if fh.read(1):
				raise OpsError("the file is longer than planned")
	emit({"ok": True, "etags": etags, "seconds": round(time.time() - started, 2)})


def cmd_fetch(a):
	with open(a.plan) as fh:
		plan = json.load(fh)
	os.makedirs(a.dir, mode=0o700, exist_ok=True)
	started = time.time()
	done = {}
	for item in plan["downloads"]:
		key = item["component"]
		dest = os.path.join(a.dir, FILES[key])
		part = dest + ".part"
		h = hashlib.sha256()
		size = 0
		try:
			req = urllib.request.Request(item["url"])
			with (
				urllib.request.urlopen(req, timeout=int(plan.get("timeout", 300))) as resp,
				open(part, "wb") as out,
			):
				for chunk in iter(lambda: resp.read(CHUNK), b""):
					out.write(chunk)
					h.update(chunk)
					size += len(chunk)
		except (urllib.error.URLError, OSError) as exc:
			if os.path.exists(part):
				os.remove(part)
			raise OpsError("download of %s failed: %s" % (key, _strip_query(exc)))
		if size != int(item["size"]) or h.hexdigest() != item["sha256"]:
			os.remove(part)
			raise OpsError("downloaded %s does not match the recorded size or checksum" % key)
		os.chmod(part, 0o600)
		os.rename(part, dest)
		done[key] = size
	manifest = {
		"id": plan.get("id", ""),
		"site": plan["site"],
		"compression": "gzip",
		"components": {
			item["component"]: {
				"file": FILES[item["component"]],
				"size": int(item["size"]),
				"sha256": item["sha256"],
			}
			for item in plan["downloads"]
		},
	}
	with open(os.path.join(a.dir, "manifest.json"), "w") as fh:
		json.dump(manifest, fh, indent=1, sort_keys=True)
	os.chmod(os.path.join(a.dir, "manifest.json"), 0o600)
	emit({"ok": True, "downloaded": done, "seconds": round(time.time() - started, 2)})


def build_parser():
	p = argparse.ArgumentParser()
	sub = p.add_subparsers(dest="cmd", required=True)

	c = sub.add_parser("collect")
	c.add_argument("--src", required=True)
	c.add_argument("--root", required=True)
	c.add_argument("--id", required=True)
	c.add_argument("--site", required=True)
	c.add_argument("--verify", type=int, default=1)
	c.set_defaults(fn=cmd_collect)

	c = sub.add_parser("verify")
	c.add_argument("--dir", required=True)
	c.set_defaults(fn=cmd_verify)

	c = sub.add_parser("delete")
	c.add_argument("--root", required=True)
	c.add_argument("--id", required=True)
	c.set_defaults(fn=cmd_delete)

	c = sub.add_parser("clean-partials")
	c.add_argument("--root", required=True)
	c.add_argument("--older-than-hours", type=float, default=24)
	c.set_defaults(fn=cmd_clean_partials)

	c = sub.add_parser("prune-legacy")
	c.add_argument("--root", required=True)
	c.add_argument("--keep", type=int, required=True)
	c.add_argument("--protect", default="")
	c.set_defaults(fn=cmd_prune_legacy)

	c = sub.add_parser("unstage")
	c.add_argument("--root", required=True)
	c.add_argument("--name", required=True)
	c.set_defaults(fn=cmd_unstage)

	c = sub.add_parser("space")
	c.add_argument("--path", required=True)
	c.set_defaults(fn=cmd_space)

	c = sub.add_parser("tar-check")
	c.add_argument("--file", required=True)
	c.add_argument("--site", required=True)
	c.add_argument("--kind", required=True, choices=["public", "private"])
	c.set_defaults(fn=cmd_tar_check)

	c = sub.add_parser("upload")
	c.add_argument("--dir", required=True)
	c.add_argument("--plan", required=True)
	c.set_defaults(fn=cmd_upload)

	c = sub.add_parser("fetch")
	c.add_argument("--dir", required=True)
	c.add_argument("--plan", required=True)
	c.set_defaults(fn=cmd_fetch)
	return p


def main(argv=None):
	args = build_parser().parse_args(argv)
	try:
		args.fn(args)
	except OpsError as exc:
		emit({"ok": False, "error": str(exc)})
		sys.exit(1)
	except Exception as exc:
		emit({"ok": False, "error": "%s: %s" % (type(exc).__name__, _strip_query(exc))})
		sys.exit(1)


if __name__ == "__main__":
	main()
