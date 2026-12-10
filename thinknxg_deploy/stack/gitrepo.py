"""Vendor-neutral Git repository handling.

* Validates repository URLs from any HTTPS Git host (GitHub, GitLab, Bitbucket,
  Gitea, self-hosted...). Ownership / organisation is never used to decide
  whether a repository is acceptable.
* Validates branch and tag names (``git check-ref-format`` rules) so they are
  safe to hand to git, bench and Ansible.
* Looks up remote refs with ``git ls-remote`` and detects Frappe app metadata
  (package name, title, version, framework requirement, required apps) straight
  from the repository without executing any of its code.
* Credentials are passed through ``GIT_ASKPASS`` and environment variables, so a
  token never appears in a command line, a URL on disk or a log.
* SSH remotes (``git@host:owner/repo.git`` / ``ssh://…``) are supported with a
  deploy key and pinned host keys (``StrictHostKeyChecking=yes``).
"""

from __future__ import annotations

import ast
import ipaddress
import os
import re
import shutil
import socket
import stat
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from .redact import redact

try:  # Python 3.11+
	import tomllib as _toml
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 benches
	try:
		import tomli as _toml  # type: ignore[no-redef]
	except ModuleNotFoundError:
		_toml = None

MAX_URL_LENGTH = 512
MAX_REF_LENGTH = 200
MAX_METADATA_FILE_BYTES = 512 * 1024
DEFAULT_TIMEOUT = 90

REF_BRANCH = "Branch"
REF_TAG = "Tag"

_HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)(?!-)[A-Za-z0-9-]{1,63}(?<!-)(\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*$")
_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._~-]+$")
_APP_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,99}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_SSH_USER_RE = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}$")
_SCP_URL_RE = re.compile(r"^(?P<user>[^@/:\s]+)@(?P<host>[^:/\s]+):(?P<path>[^\s]+)$")

# Web-UI suffixes that people paste instead of the clone URL, e.g.
# https://github.com/thinknxg/thinkNXG/tree/version-16
_WEB_REF_MARKERS = (("-", "tree"), ("tree",), ("src",), ("-", "commits"), ("commits",), ("blob",))

_DEFAULT_USERNAMES = {
	"github.com": "x-access-token",
	"gitlab.com": "oauth2",
	"bitbucket.org": "x-token-auth",
}


class RepoValidationError(ValueError):
	"""The repository URL, ref or app name is not acceptable."""


class GitOperationError(RuntimeError):
	"""A remote git operation failed (not found, auth failed, timeout...)."""


@dataclass(frozen=True)
class RepoURL:
	url: str  # normalised URL: https://host[:port]/path or ssh://user@host[:port]/path (no .git)
	host: str
	owner: str  # first path segment (organisation / user / group); informational only
	name: str  # last path segment
	path: str
	ref_hint: str | None = None  # ref extracted from a pasted web URL (…/tree/<ref>)
	scheme: str = "https"
	port: int | None = None
	ssh_user: str | None = None

	@property
	def is_ssh(self) -> bool:
		return self.scheme == "ssh"

	@property
	def clone_url(self) -> str:
		return f"{self.url}.git" if not self.url.endswith(".git") else self.url


@dataclass
class Credentials:
	token: str | None = None
	username: str | None = None
	ssh_private_key: str | None = None
	known_hosts: str | None = None

	def __bool__(self) -> bool:
		return bool(self.token or self.ssh_private_key)

	def secrets(self) -> list[str]:
		return [s for s in (self.token, self.ssh_private_key) if s]

	def __repr__(self) -> str:  # never leak the token / key through repr()/logging
		return (
			f"Credentials(username={self.username!r}, token={'***' if self.token else None}, "
			f"ssh_key={'***' if self.ssh_private_key else None})"
		)


@dataclass
class RemoteRefs:
	branches: dict[str, str] = field(default_factory=dict)
	tags: dict[str, str] = field(default_factory=dict)
	head: str | None = None


@dataclass
class AppMetadata:
	package: str | None = None
	title: str | None = None
	version: str | None = None
	frappe_spec: str | None = None
	required_apps: list[str] = field(default_factory=list)
	requires_python: str | None = None
	node_engine: str | None = None
	is_framework: bool = False
	is_frappe_app: bool = False
	commit: str | None = None
	ref: str | None = None
	ref_type: str | None = None
	warnings: list[str] = field(default_factory=list)

	def as_dict(self) -> dict:
		return asdict(self)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _is_private_address(address: str) -> bool:
	try:
		ip = ipaddress.ip_address(address)
	except ValueError:
		return False
	return (
		ip.is_private
		or ip.is_loopback
		or ip.is_link_local
		or ip.is_reserved
		or ip.is_multicast
		or ip.is_unspecified
	)


def _default_resolver(host: str) -> list[str]:
	try:
		infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
	except socket.gaierror as exc:
		raise RepoValidationError(f"Git host '{host}' could not be resolved.") from exc
	return sorted({info[4][0] for info in infos})


def parse_repo_url(
	url: str,
	*,
	allow_private_hosts: bool = False,
	allow_http: bool = False,
	allow_ssh: bool = True,
	resolve: bool = True,
	resolver: Callable[[str], list[str]] | None = None,
) -> RepoURL:
	"""Validate and normalise a Git repository URL from any hosting provider.

	HTTPS URLs (token authentication) and SSH URLs (deploy key authentication,
	``git@host:owner/repo.git`` or ``ssh://git@host[:port]/owner/repo.git``) are
	accepted. Hosts that resolve to private / loopback addresses are rejected
	unless ``allow_private_hosts`` is set (protects the controller against SSRF).
	"""
	if not isinstance(url, str) or not url.strip():
		raise RepoValidationError("Repository URL is required.")
	url = url.strip()
	if len(url) > MAX_URL_LENGTH:
		raise RepoValidationError("Repository URL is too long.")
	if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
		raise RepoValidationError("Repository URL must not contain whitespace or control characters.")
	if url.startswith(("git://", "file:", "ext::")) or "::" in url:
		raise RepoValidationError(
			"Only HTTPS (https://host/owner/repo) and SSH (git@host:owner/repo.git) repository URLs are supported."
		)
	scp = _SCP_URL_RE.match(url) if "://" not in url else None
	if url.lower().startswith("ssh://") or scp:
		if not allow_ssh:
			raise RepoValidationError("SSH repository URLs are not allowed here; use an HTTPS URL.")
		return _parse_ssh_url(
			url, scp, allow_private_hosts=allow_private_hosts, resolve=resolve, resolver=resolver
		)

	parts = urlsplit(url)
	allowed_schemes = {"https", "http"} if allow_http else {"https"}
	if parts.scheme.lower() not in allowed_schemes:
		raise RepoValidationError("Repository URL must start with https://")
	if parts.username or parts.password or "@" in parts.netloc:
		raise RepoValidationError(
			"Do not embed credentials in the repository URL. Enter the access token in the token field."
		)
	if parts.query or parts.fragment:
		raise RepoValidationError("Repository URL must not contain a query string or fragment.")

	host = (parts.hostname or "").lower()
	if not host or not (_HOSTNAME_RE.match(host) or _is_ip(host)):
		raise RepoValidationError("Repository URL has an invalid host name.")
	try:
		port = parts.port
	except ValueError as exc:
		raise RepoValidationError("Repository URL has an invalid port.") from exc

	_check_host_allowed(host, allow_private_hosts=allow_private_hosts, resolve=resolve, resolver=resolver)

	segments = [seg for seg in parts.path.split("/") if seg]
	ref_hint = None
	for marker in _WEB_REF_MARKERS:
		for idx in range(2, len(segments) - len(marker) + 1):
			if tuple(segments[idx : idx + len(marker)]) == marker and len(segments) > idx + len(marker):
				ref_hint = "/".join(segments[idx + len(marker) :])
				segments = segments[:idx]
				break
		if ref_hint:
			break

	if segments and segments[-1].endswith(".git"):
		segments[-1] = segments[-1][: -len(".git")]
	if len(segments) < 2:
		raise RepoValidationError("Repository URL must include the owner and repository name.")
	for seg in segments:
		if not _PATH_SEGMENT_RE.match(seg) or seg in (".", "..") or seg.startswith("-"):
			raise RepoValidationError(f"Repository URL contains an invalid path segment: '{seg}'.")

	path = "/".join(segments)
	netloc = host if port in (None, 443 if parts.scheme == "https" else 80) else f"{host}:{port}"
	normalised = f"{parts.scheme.lower()}://{netloc}/{path}"

	if ref_hint is not None:
		try:
			validate_ref(ref_hint)
		except RepoValidationError:
			ref_hint = None

	return RepoURL(
		url=normalised,
		host=host,
		owner=segments[0],
		name=segments[-1],
		path=path,
		ref_hint=ref_hint,
		scheme=parts.scheme.lower(),
		port=port,
	)


def _check_host_allowed(
	host: str, *, allow_private_hosts: bool, resolve: bool, resolver: Callable[[str], list[str]] | None
) -> None:
	if allow_private_hosts:
		return
	if host in ("localhost",) or host.endswith((".localhost", ".local", ".internal")):
		raise RepoValidationError("Repositories on local or internal hosts are not allowed.")
	addresses = [host] if _is_ip(host) else ((resolver or _default_resolver)(host) if resolve else [])
	if any(_is_private_address(addr) for addr in addresses):
		raise RepoValidationError(
			f"Git host '{host}' resolves to a private network address, which is not allowed."
		)


def _parse_ssh_url(
	url: str,
	scp,
	*,
	allow_private_hosts: bool,
	resolve: bool,
	resolver: Callable[[str], list[str]] | None,
) -> RepoURL:
	if scp:
		user, host, raw_path, port = scp.group("user"), scp.group("host"), scp.group("path"), None
	else:
		parts = urlsplit(url)
		if parts.password or parts.query or parts.fragment:
			raise RepoValidationError(
				"SSH repository URL must not contain a password, query string or fragment."
			)
		user, host, raw_path = parts.username or "git", parts.hostname or "", parts.path
		try:
			port = parts.port
		except ValueError as exc:
			raise RepoValidationError("Repository URL has an invalid port.") from exc
	host = (host or "").lower()
	if not _SSH_USER_RE.match(user or ""):
		raise RepoValidationError("SSH repository URL has an invalid user name.")
	if not host or host.startswith("-") or not (_HOSTNAME_RE.match(host) or _is_ip(host)):
		raise RepoValidationError("Repository URL has an invalid host name.")
	if port is not None and not 0 < port < 65536:
		raise RepoValidationError("Repository URL has an invalid port.")
	_check_host_allowed(host, allow_private_hosts=allow_private_hosts, resolve=resolve, resolver=resolver)

	segments = [seg for seg in raw_path.split("/") if seg]
	if segments and segments[-1].endswith(".git"):
		segments[-1] = segments[-1][: -len(".git")]
	if len(segments) < 2:
		raise RepoValidationError("Repository URL must include the owner and repository name.")
	for seg in segments:
		if not _PATH_SEGMENT_RE.match(seg) or seg in (".", "..") or seg.startswith("-"):
			raise RepoValidationError(f"Repository URL contains an invalid path segment: '{seg}'.")
	path = "/".join(segments)
	netloc = f"{user}@{host}" + (f":{port}" if port not in (None, 22) else "")
	return RepoURL(
		url=f"ssh://{netloc}/{path}",
		host=host,
		owner=segments[0],
		name=segments[-1],
		path=path,
		scheme="ssh",
		port=None if port in (None, 22) else port,
		ssh_user=user,
	)


def _is_ip(value: str) -> bool:
	try:
		ipaddress.ip_address(value)
		return True
	except ValueError:
		return False


def validate_ref(ref: str) -> str:
	"""Validate a branch / tag name using git's check-ref-format rules."""
	if not isinstance(ref, str) or not ref.strip():
		raise RepoValidationError("Branch or tag is required.")
	ref = ref.strip()
	problems = (
		len(ref) > MAX_REF_LENGTH,
		ref.startswith(("-", "/", ".")),
		ref.endswith(("/", ".", ".lock")),
		".." in ref,
		"//" in ref,
		"@{" in ref,
		ref == "@",
		any(ch in ref for ch in " ~^:?*[\\\"'`$;&|<>(){}!#"),
		any(ord(ch) < 32 or ord(ch) == 127 for ch in ref),
		any(part.startswith(".") or part.endswith(".lock") for part in ref.split("/")),
	)
	if any(problems):
		raise RepoValidationError(f"'{ref}' is not a valid branch or tag name.")
	return ref


def validate_app_name(name: str) -> str:
	"""Frappe app (python package) names: lowercase letters, digits and underscores."""
	if not isinstance(name, str) or not _APP_NAME_RE.match(name.strip()):
		raise RepoValidationError(
			"App name must start with a letter and contain only lowercase letters, digits and underscores."
		)
	return name.strip()


def scrub_app_name(name: str) -> str:
	return re.sub(r"[^a-z0-9_]", "_", (name or "").strip().lower().replace("-", "_")).strip("_")


def default_username(host: str) -> str:
	return _DEFAULT_USERNAMES.get(host.lower(), "git")


def authenticated_url(repo: RepoURL | str, credentials: Credentials | None) -> str:
	"""Clone URL with credentials embedded.

	Only used to build the ``apps.json`` that is handed to the image build as a
	BuildKit *secret* (never stored on a document, never logged).
	"""
	repo = parse_repo_url(repo, resolve=False, allow_private_hosts=True) if isinstance(repo, str) else repo
	if repo.is_ssh or not credentials or not credentials.token:
		return repo.url
	from urllib.parse import quote

	username = quote(credentials.username or default_username(repo.host), safe="")
	token = quote(credentials.token or "", safe="")
	scheme, rest = repo.url.split("://", 1)
	return f"{scheme}://{username}:{token}@{rest}"


# ---------------------------------------------------------------------------
# Metadata parsing (pure functions, never execute repository code)
# ---------------------------------------------------------------------------


def _parse_toml(text: str) -> dict:
	if _toml is not None:
		try:
			return _toml.loads(text)
		except Exception:
			return {}
	# Minimal fallback: [section] + key = "value" lines only.
	data: dict = {}
	section = data
	for raw in text.splitlines():
		line = raw.split("#", 1)[0].strip()
		if not line:
			continue
		if line.startswith("[") and line.endswith("]"):
			section = data
			for key in line.strip("[]").split("."):
				section = section.setdefault(key.strip().strip('"'), {})
			continue
		if "=" in line:
			key, value = line.split("=", 1)
			value = value.strip()
			if value[:1] in ('"', "'") and value[-1:] == value[:1]:
				section[key.strip().strip('"')] = value[1:-1]
	return data


def parse_pyproject(text: str) -> dict:
	"""Extract name, requires-python and the bench framework requirement."""
	data = _parse_toml(text or "")
	project = data.get("project") or {}
	bench = (data.get("tool") or {}).get("bench") or {}
	frappe_deps = bench.get("frappe-dependencies") or {}
	return {
		"name": project.get("name"),
		"requires_python": project.get("requires-python"),
		"frappe_spec": frappe_deps.get("frappe"),
		"app_dependencies": {k: v for k, v in frappe_deps.items() if k != "frappe"},
	}


def parse_setup_py_name(text: str) -> str | None:
	match = re.search(r"""name\s*=\s*["']([A-Za-z0-9_\-]+)["']""", text or "")
	return match.group(1) if match else None


def parse_hooks(text: str) -> dict:
	"""Read literal assignments from hooks.py with ``ast`` (no code execution)."""
	result: dict = {"app_name": None, "app_title": None, "required_apps": []}
	try:
		tree = ast.parse(text or "")
	except SyntaxError:
		return result
	for node in tree.body:
		if not isinstance(node, ast.Assign):
			continue
		for target in node.targets:
			if isinstance(target, ast.Name) and target.id in result:
				try:
					value = ast.literal_eval(node.value)
				except (ValueError, SyntaxError, TypeError):
					continue
				if target.id == "required_apps":
					if isinstance(value, list | tuple):
						result["required_apps"] = [_required_app_name(v) for v in value if isinstance(v, str)]
				elif isinstance(value, str):
					result[target.id] = value
	return result


def _required_app_name(value: str) -> str:
	"""required_apps entries may be 'erpnext' or 'frappe/erpnext' (marketplace style)."""
	return scrub_app_name(value.strip().rstrip("/").split("/")[-1])


def parse_init_version(text: str) -> str | None:
	match = re.search(r"""^__version__\s*=\s*["']([^"']+)["']""", text or "", re.MULTILINE)
	return match.group(1) if match else None


def parse_node_engine(text: str) -> str | None:
	import json

	try:
		return ((json.loads(text or "{}") or {}).get("engines") or {}).get("node")
	except ValueError:
		return None


def detect_metadata(read_file: Callable[[str], str | None], files: list[str]) -> AppMetadata:
	"""Build AppMetadata from a repository file listing and a file reader."""
	meta = AppMetadata()
	file_set = set(files)

	pyproject = parse_pyproject(read_file("pyproject.toml") or "") if "pyproject.toml" in file_set else {}
	package = pyproject.get("name")
	if not package and "setup.py" in file_set:
		package = parse_setup_py_name(read_file("setup.py") or "")
	package = scrub_app_name(package) if package else None

	if not package or f"{package}/hooks.py" not in file_set:
		candidates = sorted(
			str(PurePosixPath(f).parent)
			for f in files
			if f.count("/") == 1
			and f.endswith("/hooks.py")
			and f"{PurePosixPath(f).parent}/modules.txt" in file_set
		)
		if candidates:
			if package and package not in candidates:
				meta.warnings.append(
					f"Package name '{package}' from pyproject.toml does not match the app module '{candidates[0]}'."
				)
			package = candidates[0]

	meta.package = package
	meta.requires_python = pyproject.get("requires_python")
	meta.frappe_spec = pyproject.get("frappe_spec")

	if package and f"{package}/hooks.py" in file_set:
		meta.is_frappe_app = f"{package}/modules.txt" in file_set
		hooks = parse_hooks(read_file(f"{package}/hooks.py") or "")
		meta.title = hooks.get("app_title")
		if hooks.get("app_name") and scrub_app_name(hooks["app_name"]) != package:
			meta.warnings.append(f"hooks.app_name '{hooks['app_name']}' differs from package '{package}'.")
		meta.required_apps = [a for a in hooks.get("required_apps", []) if a and a != package]
		for dep in pyproject.get("app_dependencies", {}):
			dep = scrub_app_name(dep)
			if dep and dep not in meta.required_apps and dep != package:
				meta.required_apps.append(dep)
		if f"{package}/__init__.py" in file_set:
			meta.version = parse_init_version(read_file(f"{package}/__init__.py") or "")

	if "package.json" in file_set:
		meta.node_engine = parse_node_engine(read_file("package.json") or "")

	meta.is_framework = meta.package == "frappe"
	if meta.is_framework:
		meta.required_apps = []
	return meta


# ---------------------------------------------------------------------------
# Remote operations
# ---------------------------------------------------------------------------

_ASKPASS_SCRIPT = """#!/bin/sh
case "$1" in
  Username*|username*) printf '%s\\n' "$THINKNXG_GIT_USERNAME" ;;
  *) printf '%s\\n' "$THINKNXG_GIT_PASSWORD" ;;
esac
"""


# Network / TLS settings that must survive the scrubbed environment.
_PASSTHROUGH_ENV = (
	"HTTPS_PROXY",
	"HTTP_PROXY",
	"NO_PROXY",
	"https_proxy",
	"http_proxy",
	"no_proxy",
	"GIT_SSL_CAINFO",
	"SSL_CERT_FILE",
	"SSL_CERT_DIR",
)


def ssh_command(
	key_file: str, known_hosts_file: str, *, ssh_bin: str = "ssh", config_file: str | None = None
) -> list[str]:
	"""Locked-down ssh invocation for git: only the given key, only pinned host keys."""
	return [
		ssh_bin,
		"-F",
		config_file or os.devnull,
		"-i",
		key_file,
		"-o",
		"IdentitiesOnly=yes",
		"-o",
		"IdentityAgent=none",
		"-o",
		f"UserKnownHostsFile={known_hosts_file}",
		"-o",
		f"GlobalKnownHostsFile={os.devnull}",
		"-o",
		"StrictHostKeyChecking=yes",
		"-o",
		"UpdateHostKeys=no",
		"-o",
		"BatchMode=yes",
		"-o",
		"PasswordAuthentication=no",
		"-o",
		"KbdInteractiveAuthentication=no",
		"-o",
		"ConnectTimeout=20",
		"-o",
		"ProxyCommand=none",
		"-o",
		"PermitLocalCommand=no",
		"-o",
		"ClearAllForwardings=yes",
	]


class GitClient:
	"""Thin, injection-safe wrapper around the git CLI for remote lookups."""

	def __init__(self, *, timeout: int = DEFAULT_TIMEOUT, git_bin: str | None = None):
		self.timeout = timeout
		self.git_bin = git_bin or shutil.which("git")
		if not self.git_bin:
			raise GitOperationError("git is not installed on the controller.")

	# -- plumbing --------------------------------------------------------

	def _run(
		self, args: list[str], *, repo: RepoURL, credentials: Credentials | None, cwd: str | None = None
	):
		with tempfile.TemporaryDirectory(prefix="thinknxg-git-") as tmp:
			env = {
				"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
				"HOME": tmp,
				"GIT_TERMINAL_PROMPT": "0",
				"GIT_CONFIG_NOSYSTEM": "1",
				"GIT_CONFIG_GLOBAL": os.devnull,
				"LC_ALL": "C",
			}
			for passthrough in _PASSTHROUGH_ENV:
				if os.environ.get(passthrough):
					env[passthrough] = os.environ[passthrough]
			if repo.is_ssh:
				ssh_bin = shutil.which("ssh")
				if not ssh_bin:
					raise GitOperationError(
						"ssh is not installed on the controller (package openssh-client)."
					)
				if not credentials or not credentials.ssh_private_key:
					raise GitOperationError(f"A deploy key is required to access {repo.url}.")
				if not credentials.known_hosts:
					raise GitOperationError(f"The SSH host key of {repo.host} has not been confirmed yet.")
				key_file = os.path.join(tmp, "deploy_key")
				fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
				with os.fdopen(fd, "w") as fh:
					fh.write(credentials.ssh_private_key.strip() + "\n")
				known_hosts_file = os.path.join(tmp, "known_hosts")
				with open(known_hosts_file, "w") as fh:
					fh.write(credentials.known_hosts)
				import shlex

				env["GIT_SSH_COMMAND"] = shlex.join(ssh_command(key_file, known_hosts_file, ssh_bin=ssh_bin))
				env["GIT_SSH_VARIANT"] = "ssh"
			elif credentials and credentials.token:
				askpass = os.path.join(tmp, "askpass.sh")
				with open(askpass, "w") as fh:
					fh.write(_ASKPASS_SCRIPT)
				os.chmod(askpass, stat.S_IRWXU)
				env.update(
					{
						"GIT_ASKPASS": askpass,
						"THINKNXG_GIT_USERNAME": credentials.username or default_username(repo.host),
						"THINKNXG_GIT_PASSWORD": credentials.token or "",
					}
				)
			cmd = [
				self.git_bin,
				"-c",
				"credential.helper=",
				"-c",
				"protocol.allow=never",
				"-c",
				f"protocol.{repo.url.split('://', 1)[0]}.allow=always",
				"-c",
				"core.hooksPath=/dev/null",
				*args,
			]
			try:
				proc = subprocess.run(
					cmd,
					cwd=cwd,
					env=env,
					capture_output=True,
					text=True,
					timeout=self.timeout,
					check=False,
				)
			except subprocess.TimeoutExpired as exc:
				raise GitOperationError(f"Timed out while contacting {repo.host}.") from exc
			secrets = credentials.secrets() if credentials else []
			if proc.returncode != 0:
				raise GitOperationError(self._explain(proc.stderr, repo, secrets))
			return proc.stdout

	@staticmethod
	def _explain(stderr: str, repo: RepoURL, secrets: list[str]) -> str:
		text = (stderr or "").lower()
		if "host key verification failed" in text or "remote host identification has changed" in text:
			return (
				f"The SSH host key of {repo.host} does not match the pinned key. "
				"If the host changed its keys, confirm the new fingerprint and update the host keys."
			)
		if "permission denied (publickey" in text:
			return f"The deploy key was rejected by {repo.host}. Add the public key as a deploy key of the repository."
		if "connection refused" in text or "connection timed out" in text or "no route to host" in text:
			return f"Could not connect to {repo.host} over SSH."
		if "authentication failed" in text or "could not read username" in text or "403" in text:
			return f"Authentication failed for {repo.url}. Check the access token and its repository permissions."
		if (
			("not found" in text and "remote branch" not in text)
			or "repository not found" in text
			or "404" in text
		):
			return f"Repository {repo.url} was not found, or it is private and needs an access token."
		if "remote branch" in text and "not found" in text:
			return "The requested branch or tag does not exist in the repository."
		if "could not resolve host" in text:
			return f"Could not resolve Git host {repo.host}."
		return f"Git operation failed: {redact(stderr.strip()[-500:], secrets)}"

	# -- public API ------------------------------------------------------

	def ls_remote(self, repo: RepoURL, credentials: Credentials | None = None) -> RemoteRefs:
		out = self._run(["ls-remote", "--symref", "--", repo.clone_url], repo=repo, credentials=credentials)
		return parse_ls_remote(out)

	def resolve_ref(
		self, repo: RepoURL, ref: str, ref_type: str | None = None, credentials: Credentials | None = None
	) -> tuple[str, str]:
		"""Return (ref_type, commit_sha) for a branch or tag; raises if it does not exist."""
		ref = validate_ref(ref)
		refs = self.ls_remote(repo, credentials)
		if ref_type in (None, REF_BRANCH) and ref in refs.branches:
			return REF_BRANCH, refs.branches[ref]
		if ref_type in (None, REF_TAG) and ref in refs.tags:
			return REF_TAG, refs.tags[ref]
		kind = (ref_type or "branch or tag").lower()
		raise GitOperationError(f"The {kind} '{ref}' does not exist in {repo.url}.")

	def fetch_metadata(
		self, repo: RepoURL, ref: str, credentials: Credentials | None = None, ref_type: str | None = None
	) -> AppMetadata:
		ref_type, commit = self.resolve_ref(repo, ref, ref_type, credentials)
		with tempfile.TemporaryDirectory(prefix="thinknxg-meta-") as tmp:
			target = os.path.join(tmp, "repo")
			self._run(
				[
					"clone",
					"--quiet",
					"--depth",
					"1",
					"--filter=blob:none",
					"--no-checkout",
					"--single-branch",
					"--branch",
					ref,
					"--",
					repo.clone_url,
					target,
				],
				repo=repo,
				credentials=credentials,
			)
			listing = self._run(
				["-C", target, "ls-tree", "-r", "--name-only", "HEAD"], repo=repo, credentials=credentials
			)
			files = [line for line in listing.splitlines() if line.count("/") <= 1]

			def read_file(path: str) -> str | None:
				try:
					content = self._run(
						["-C", target, "show", f"HEAD:{path}"], repo=repo, credentials=credentials
					)
				except GitOperationError:
					return None
				return content[:MAX_METADATA_FILE_BYTES]

			meta = detect_metadata(read_file, files)
		meta.commit, meta.ref, meta.ref_type = commit, ref, ref_type
		return meta


def parse_ls_remote(output: str) -> RemoteRefs:
	refs = RemoteRefs()
	peeled: dict[str, str] = {}
	for line in (output or "").splitlines():
		if line.startswith("ref: ") and "\tHEAD" in line:
			target = line[5:].split("\t", 1)[0]
			if target.startswith("refs/heads/"):
				refs.head = target[len("refs/heads/") :]
			continue
		sha, _, name = line.partition("\t")
		if not _SHA_RE.match(sha.strip()):
			continue
		if name.startswith("refs/heads/"):
			refs.branches[name[len("refs/heads/") :]] = sha
		elif name.startswith("refs/tags/"):
			tag = name[len("refs/tags/") :]
			if tag.endswith("^{}"):
				peeled[tag[:-3]] = sha
			else:
				refs.tags[tag] = sha
	refs.tags.update({tag: sha for tag, sha in peeled.items()})
	return refs
