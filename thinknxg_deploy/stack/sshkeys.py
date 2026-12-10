"""SSH deploy keys and pinned host keys for Git access over SSH.

* Deploy keys are Ed25519 keys generated here (or supplied by the user). Keys
  protected by a passphrase are rejected: builds run unattended.
* Host keys are pinned: every SSH connection runs with
  ``StrictHostKeyChecking=yes`` against the ``known_hosts`` lines stored on the
  app source. They are obtained once with ``ssh-keyscan`` and shown as
  SHA256 fingerprints so they can be compared with the host's published ones.
"""

from __future__ import annotations

import base64
import hashlib
import re
import shutil
import subprocess

from .gitrepo import RepoValidationError

ALLOWED_HOST_KEY_TYPES = (
	"ssh-ed25519",
	"ecdsa-sha2-nistp256",
	"ecdsa-sha2-nistp384",
	"ecdsa-sha2-nistp521",
	"ssh-rsa",
	"sk-ssh-ed25519@openssh.com",
	"sk-ecdsa-sha2-nistp256@openssh.com",
)
MAX_KEY_BYTES = 16 * 1024
_KNOWN_HOST_RE = re.compile(r"^(\S+)\s+(\S+)\s+([A-Za-z0-9+/=]+)(\s.*)?$")
_HOST_PATTERN_RE = re.compile(
	r"^(\[[A-Za-z0-9.:-]+\]:\d{1,5}|[A-Za-z0-9.:-]+|\|1\|[A-Za-z0-9+/=]+\|[A-Za-z0-9+/=]+)$"
)


class SSHKeyError(RepoValidationError):
	"""An SSH key or known_hosts entry is not acceptable."""


def _crypto():
	try:
		from cryptography.hazmat.primitives import serialization
		from cryptography.hazmat.primitives.asymmetric import ed25519
	except ImportError as exc:  # pragma: no cover - cryptography ships with Frappe
		raise SSHKeyError("The 'cryptography' package is required for SSH deploy keys.") from exc
	return serialization, ed25519


def _public_openssh(private_key, comment: str | None) -> str:
	serialization, _ = _crypto()
	public = private_key.public_key().public_bytes(
		encoding=serialization.Encoding.OpenSSH, format=serialization.PublicFormat.OpenSSH
	)
	text = public.decode()
	return f"{text} {comment}" if comment else text


def generate_deploy_key(comment: str = "thinknxg-deploy") -> tuple[str, str]:
	"""Return (private_key_openssh, public_key_openssh) for a new Ed25519 key."""
	serialization, ed25519 = _crypto()
	comment = re.sub(r"[^A-Za-z0-9@._-]", "-", comment)[:100]
	key = ed25519.Ed25519PrivateKey.generate()
	private = key.private_bytes(
		encoding=serialization.Encoding.PEM,
		format=serialization.PrivateFormat.OpenSSH,
		encryption_algorithm=serialization.NoEncryption(),
	).decode()
	return private, _public_openssh(key, comment)


def load_private_key(text: str, comment: str | None = None) -> tuple[str, str]:
	"""Validate a user-supplied private key; return (normalised_private, public).

	Accepts unencrypted OpenSSH, PKCS#8 and PEM (RSA/EC/Ed25519) keys.
	"""
	serialization, _ = _crypto()
	if not isinstance(text, str) or not text.strip():
		raise SSHKeyError("A private key is required.")
	data = text.strip().replace("\r\n", "\n").encode()
	if len(data) > MAX_KEY_BYTES:
		raise SSHKeyError("The private key is too large.")
	if b"PRIVATE KEY" not in data:
		raise SSHKeyError("This does not look like a private key. Paste the private key, not the .pub file.")
	try:
		if data.startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----"):
			key = serialization.load_ssh_private_key(data, password=None)
		else:
			key = serialization.load_pem_private_key(data, password=None)
	except TypeError as exc:
		raise SSHKeyError("Keys protected by a passphrase cannot be used for unattended builds.") from exc
	except (ValueError, Exception) as exc:  # cryptography raises several types
		if "password" in str(exc).lower() or "encrypted" in str(exc).lower():
			raise SSHKeyError("Keys protected by a passphrase cannot be used for unattended builds.") from exc
		raise SSHKeyError("The private key could not be read.") from exc
	private = key.private_bytes(
		encoding=serialization.Encoding.PEM,
		format=serialization.PrivateFormat.OpenSSH,
		encryption_algorithm=serialization.NoEncryption(),
	).decode()
	return private, _public_openssh(key, comment)


def public_key_fingerprint(public_key: str) -> str:
	"""SHA256 fingerprint in ssh-keygen format (``SHA256:…``)."""
	parts = (public_key or "").split()
	if len(parts) < 2:
		raise SSHKeyError("Invalid public key.")
	try:
		blob = base64.b64decode(parts[1], validate=True)
	except ValueError as exc:
		raise SSHKeyError("Invalid public key.") from exc
	return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def known_hosts_pattern(host: str, port: int | None) -> str:
	return host if port in (None, 22) else f"[{host}]:{port}"


def validate_known_hosts(text: str, host: str | None = None, port: int | None = None) -> str:
	"""Normalise known_hosts content. Only plain host-key lines are accepted
	(no @cert-authority / @revoked markers, no options). When ``host`` is
	given, at least one line must match it."""
	lines = []
	for raw in (text or "").replace("\r\n", "\n").split("\n"):
		line = raw.strip()
		if not line or line.startswith("#"):
			continue
		match = _KNOWN_HOST_RE.match(line)
		if not match or line.startswith("@"):
			raise SSHKeyError(f"Invalid known_hosts line: {line[:80]}")
		hosts, key_type, blob = match.group(1), match.group(2), match.group(3)
		if key_type not in ALLOWED_HOST_KEY_TYPES:
			raise SSHKeyError(f"Unsupported host key type: {key_type}")
		if not all(_HOST_PATTERN_RE.match(h) for h in hosts.split(",")):
			raise SSHKeyError(f"Invalid host in known_hosts line: {hosts[:80]}")
		try:
			base64.b64decode(blob, validate=True)
		except ValueError as exc:
			raise SSHKeyError("Invalid host key data in known_hosts.") from exc
		lines.append(f"{hosts} {key_type} {blob}")
	if not lines:
		raise SSHKeyError("No host keys provided.")
	if host:
		pattern = known_hosts_pattern(host, port)
		if not any(pattern in line.split(" ", 1)[0].split(",") or line.startswith("|1|") for line in lines):
			raise SSHKeyError(f"The host keys do not include {pattern}.")
	return "\n".join(dict.fromkeys(lines)) + "\n"


def host_key_fingerprints(known_hosts: str) -> list[str]:
	"""Human-readable ``type SHA256:…`` fingerprints of known_hosts lines."""
	out = []
	for line in (known_hosts or "").splitlines():
		parts = line.split()
		if len(parts) >= 3:
			out.append(f"{parts[1]} {public_key_fingerprint(parts[1] + ' ' + parts[2])}")
	return out


def scan_host_keys(host: str, port: int | None = None, timeout: int = 10) -> str:
	"""Fetch a host's public keys with ssh-keyscan (trust on first use)."""
	keyscan = shutil.which("ssh-keyscan")
	if not keyscan:
		raise SSHKeyError("ssh-keyscan is not installed on the controller (package openssh-client).")
	if host.startswith("-"):
		raise SSHKeyError("Invalid host.")
	cmd = [keyscan, "-T", str(timeout), "-t", "ed25519,ecdsa,rsa", "-p", str(port or 22), "--", host]
	try:
		proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 5, check=False)
	except subprocess.TimeoutExpired as exc:
		raise SSHKeyError(f"Timed out while contacting {host} over SSH.") from exc
	lines = [line for line in proc.stdout.splitlines() if line and not line.startswith("#")]
	if not lines:
		raise SSHKeyError(f"Could not read SSH host keys from {known_hosts_pattern(host, port)}.")
	return validate_known_hosts("\n".join(lines), host, port)
