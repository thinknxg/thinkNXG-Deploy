"""Credential redaction helpers.

Every piece of text that leaves the controller (Ansible logs, error logs, UI
messages) is passed through :func:`redact` so Git tokens, passwords embedded in
URLs and well-known secret variables are never shown.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

MASK = "********"

# scheme://user:password@host  or  scheme://token@host
_URL_CREDENTIALS = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)(?P<cred>[^/@\s\"']+)@")

# PEM / OpenSSH private key blocks (deploy keys)
_PRIVATE_KEY_BLOCK = re.compile(
	r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S
)

# Well-known token formats (GitHub, GitLab, Bitbucket app passwords, generic bearer)
_TOKEN_PATTERNS = [
	re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
	re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
	re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}\b"),
	re.compile(r"(?i)\b(bearer|token)\s+[A-Za-z0-9._\-]{16,}"),
]

# KEY=value / "key": "value" pairs whose value must be hidden
_SECRET_KEYS = (
	"APPS_JSON_BASE64",
	"apps_json_base64",
	"apps_json",
	"ADMIN_PASSWORD",
	"admin_password",
	"DB_PASSWORD",
	"db_password",
	"MYSQL_ROOT_PASSWORD",
	"MARIADB_ROOT_PASSWORD",
	"traefik_password",
	"pat_token",
	"git_token",
	"frappe_path_secret",
	"ssh_bundle",
	"ssh_private_key",
	"private_key",
)
_KV_PATTERN = re.compile(
	r"(?P<key>\b(?:" + "|".join(re.escape(k) for k in _SECRET_KEYS) + r")\b[\"']?\s*[:=]\s*[\"']?)"
	r"(?P<value>[^\"'\s,}]+)"
)


def redact(text: Any, secrets: Iterable[str] | None = None) -> Any:
	"""Return ``text`` with credentials masked. Non-strings are returned unchanged."""
	if not isinstance(text, str) or not text:
		return text

	for secret in secrets or ():
		if secret and len(secret) >= 4:
			text = text.replace(secret, MASK)

	text = _PRIVATE_KEY_BLOCK.sub(MASK, text)
	text = _URL_CREDENTIALS.sub(_mask_url_credentials, text)
	for pattern in _TOKEN_PATTERNS:
		text = pattern.sub(MASK, text)
	text = _KV_PATTERN.sub(lambda m: f"{m.group('key')}{MASK}", text)
	return text


def _mask_url_credentials(match: re.Match) -> str:
	scheme, cred = match.group("scheme"), match.group("cred")
	# ssh://git@host carries a login name, not a secret.
	if scheme.lower() == "ssh://" and ":" not in cred:
		return match.group(0)
	return f"{scheme}{MASK}@"


def redact_obj(value: Any, secrets: Iterable[str] | None = None) -> Any:
	"""Recursively redact strings inside dicts / lists (e.g. Ansible JSON output)."""
	secrets = list(secrets or ())
	if isinstance(value, str):
		return redact(value, secrets)
	if isinstance(value, dict):
		out = {}
		for key, item in value.items():
			if isinstance(key, str) and key in _SECRET_KEYS and item:
				out[key] = MASK
			else:
				out[key] = redact_obj(item, secrets)
		return out
	if isinstance(value, list | tuple):
		return type(value)(redact_obj(item, secrets) for item in value)
	return value
