#!/usr/bin/env python3
"""Runs inside the image builder before `bench init` when apps or the framework
come from SSH remotes.

Reads the ssh bundle (a BuildKit secret) and writes one host alias per source
into a private ssh config, each with its own deploy key and pinned host keys:

    Host thinknxg-acme-app
        HostName github.com
        IdentityFile <dir>/thinknxg-acme-app.key
        StrictHostKeyChecking yes
        ...

apps.json refers to sources as ssh://git@thinknxg-acme-app/acme/app.git, so
each repository is fetched with its own deploy key (GitHub and others accept a
deploy key for one repository only). The directory lives under /tmp and is
deleted in the same RUN step, so no key reaches an image layer.

Only the standard library is used. Arguments: <ssh_bundle.json> <output dir>
Prints the ssh config path (empty when there is nothing to set up).
"""

import json
import os
import re
import sys

ALIAS = re.compile(r"^thinknxg-[a-z0-9-]{1,60}$")
HOST = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
USER = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}$")


def main():
	bundle_path, out_dir = sys.argv[1], sys.argv[2]
	if not os.path.exists(bundle_path) or not os.path.getsize(bundle_path):
		return
	with open(bundle_path) as fh:
		bundle = json.load(fh)
	hosts = bundle.get("hosts") or []
	if not hosts:
		return

	os.makedirs(out_dir, mode=0o700, exist_ok=True)
	os.chmod(out_dir, 0o700)
	known_hosts = os.path.join(out_dir, "known_hosts")
	config_lines = []
	all_host_keys = []
	for entry in hosts:
		alias, hostname, user = entry["alias"], entry["hostname"], entry.get("user") or "git"
		port = int(entry.get("port") or 22)
		if (
			not ALIAS.match(alias)
			or not HOST.match(hostname)
			or hostname.startswith("-")
			or not USER.match(user)
		):
			raise SystemExit(f"Invalid ssh source entry for {alias!r}")
		if not 0 < port < 65536:
			raise SystemExit(f"Invalid port for {alias!r}")
		key_path = os.path.join(out_dir, f"{alias}.key")
		fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
		with os.fdopen(fd, "w") as fh:
			fh.write(entry["key"].strip() + "\n")
		all_host_keys.append(entry["known_hosts"].strip())
		config_lines += [
			f"Host {alias}",
			f"    HostName {hostname}",
			f"    Port {port}",
			f"    User {user}",
			f"    IdentityFile {key_path}",
			"",
		]

	with open(known_hosts, "w") as fh:
		fh.write("\n".join(all_host_keys) + "\n")
	config_lines += [
		"Host *",
		"    IdentitiesOnly yes",
		"    IdentityAgent none",
		f"    UserKnownHostsFile {known_hosts}",
		"    GlobalKnownHostsFile /dev/null",
		"    StrictHostKeyChecking yes",
		"    UpdateHostKeys no",
		"    BatchMode yes",
		"    PasswordAuthentication no",
		"    KbdInteractiveAuthentication no",
		"    ConnectTimeout 30",
		"    ClearAllForwardings yes",
		"",
	]
	config = os.path.join(out_dir, "config")
	fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
	with os.fdopen(fd, "w") as fh:
		fh.write("\n".join(config_lines))
	print(config)


if __name__ == "__main__":
	main()
