"""SSH sources in image builds.

GitHub (and most hosts) accept a deploy key for exactly one repository, so a
build that clones several private repositories over SSH needs a separate key
per repository. Each SSH source gets a build-only host alias
(``thinknxg-<package>``) that the in-image ``ssh_setup.py`` maps to the real
host, port, user, deploy key and pinned host keys.

The bundle produced here contains private keys: it must only ever be handed to
the build as a secret.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .gitrepo import Credentials, RepoURL, RepoValidationError
from .sshkeys import load_private_key, validate_known_hosts

_ALIAS_CLEAN = re.compile(r"[^a-z0-9]+")


def alias_for(name: str) -> str:
	slug = _ALIAS_CLEAN.sub("-", (name or "").lower()).strip("-")[:50] or "source"
	return f"thinknxg-{slug}"


@dataclass
class SSHBundle:
	hosts: list[dict] = field(default_factory=list)
	_aliases: set[str] = field(default_factory=set)

	def __bool__(self) -> bool:
		return bool(self.hosts)

	def add(self, name: str, repo: RepoURL, credentials: Credentials | None) -> str:
		"""Register an SSH source and return the clone URL to use in the build."""
		if not repo.is_ssh:
			raise RepoValidationError("Not an SSH repository URL.")
		if not credentials or not credentials.ssh_private_key or not credentials.known_hosts:
			raise RepoValidationError(f"{name}: an SSH source needs a deploy key and pinned host keys.")
		load_private_key(credentials.ssh_private_key)
		validate_known_hosts(credentials.known_hosts, repo.host, repo.port)

		alias, n = alias_for(name), 2
		base = alias
		while alias in self._aliases:
			alias, n = f"{base}-{n}", n + 1
		self._aliases.add(alias)
		self.hosts.append(
			{
				"alias": alias,
				"hostname": repo.host,
				"port": repo.port or 22,
				"user": repo.ssh_user or "git",
				"key": credentials.ssh_private_key.strip(),
				"known_hosts": credentials.known_hosts.strip(),
				"display_url": repo.url,
			}
		)
		return f"ssh://{repo.ssh_user or 'git'}@{alias}/{repo.path}.git"

	def secrets(self) -> list[str]:
		return [h["key"] for h in self.hosts]

	def dumps(self) -> str:
		return json.dumps({"hosts": self.hosts}) if self.hosts else "{}"
