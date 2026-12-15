"""Pre-flight and status checks for Let's Encrypt certificates.

Plain Python with no Frappe imports, so it can be tested on its own. Everything here is
read-only: it resolves the domain, opens TCP connections to the *server's own address* (never to
an address taken from DNS, so a domain cannot point these checks at an internal host) and reads
the certificate that the server presents.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import re
import socket
import ssl
from typing import Any

DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
# Names Let's Encrypt cannot issue for, and dynamic-DNS suffixes that are rate limited or private.
NO_PUBLIC_CERT_SUFFIXES = (".local", ".localhost", ".internal", ".test", ".example", ".invalid", ".lan")
LETSENCRYPT_ISSUER_HINT = "let's encrypt"


def clean_domain(domain: str | None) -> str:
	return (domain or "").strip().lower().rstrip(".")


def validate_domain(domain: str) -> str | None:
	"""Why the domain cannot get a public certificate, or None."""
	domain = clean_domain(domain)
	if not domain or not DOMAIN_RE.match(domain):
		return "Enter a valid domain name, for example erp.example.com."
	if domain.startswith("*."):
		return "Wildcard certificates need a DNS challenge and are not supported here."
	try:
		ipaddress.ip_address(domain)
		return "A certificate cannot be issued for an IP address."
	except ValueError:
		pass
	if domain.endswith(NO_PUBLIC_CERT_SUFFIXES):
		return "Let's Encrypt cannot issue certificates for private or reserved names."
	return None


def validate_email(email: str | None) -> str | None:
	email = (email or "").strip()
	if not email or len(email) > 254 or not EMAIL_RE.match(email):
		return "Enter a valid email address for certificate notices."
	if email.lower().endswith(("@example.com", "@example.org", "@localhost")):
		return "Let's Encrypt rejects example addresses. Use a real mailbox."
	return None


def _tcp_open(ip: str, port: int, timeout: float) -> tuple[bool, str]:
	try:
		with socket.create_connection((ip, port), timeout=timeout):
			return True, ""
	except TimeoutError:
		return False, "timed out"
	except OSError as exc:
		return False, exc.strerror or str(exc)


def check_dns(domain: str, server_ip: str) -> dict[str, Any]:
	try:
		infos = socket.getaddrinfo(domain, None, proto=socket.IPPROTO_TCP)
	except socket.gaierror:
		infos = []
	ips = sorted({i[4][0] for i in infos})
	if not ips:
		return {
			"key": "dns",
			"ok": False,
			"title": "DNS record",
			"message": f"No A record found for {domain}. Create an A record that points to {server_ip}.",
		}
	if server_ip in ips:
		extra = [ip for ip in ips if ip != server_ip and ":" not in ip]
		note = f" It also resolves to {', '.join(extra)}, which can make validation fail." if extra else ""
		return {
			"key": "dns",
			"ok": not extra,
			"title": "DNS record",
			"message": f"{domain} resolves to {server_ip}.{note}",
		}
	return {
		"key": "dns",
		"ok": False,
		"title": "DNS record",
		"message": f"{domain} resolves to {', '.join(ips)}, not {server_ip}. Update the A record and wait for DNS to propagate.",
	}


def check_port(server_ip: str, port: int, label: str, timeout: float = 5.0) -> dict[str, Any]:
	ok, why = _tcp_open(server_ip, port, timeout)
	return {
		"key": f"port{port}",
		"ok": ok,
		"title": label,
		"message": (
			f"Port {port} on {server_ip} accepts connections."
			if ok
			else f"Port {port} on {server_ip} is not reachable ({why}). Open it in the server firewall and the provider's security group."
		),
	}


def check_prerequisites(domain: str, server_ip: str, timeout: float = 5.0) -> dict[str, Any]:
	"""DNS, HTTP (80) and HTTPS (443) checks. Let's Encrypt validates over the TLS challenge on 443."""
	domain = clean_domain(domain)
	problem = validate_domain(domain)
	if problem:
		return {
			"ok": False,
			"checks": [{"key": "domain", "ok": False, "title": "Domain", "message": problem}],
		}
	try:
		ipaddress.ip_address(server_ip)
	except ValueError:
		return {
			"ok": False,
			"checks": [
				{
					"key": "server",
					"ok": False,
					"title": "Server",
					"message": "The server has no valid IP address.",
				}
			],
		}
	checks = [
		{
			"key": "domain",
			"ok": True,
			"title": "Domain",
			"message": f"{domain} can receive a public certificate.",
		},
		check_dns(domain, server_ip),
		check_port(server_ip, 80, "HTTP (port 80)", timeout),
		check_port(server_ip, 443, "HTTPS (port 443)", timeout),
	]
	return {"ok": all(c["ok"] for c in checks), "checks": checks}


def _parse_der(der: bytes) -> dict[str, Any]:
	from cryptography import x509
	from cryptography.x509.oid import NameOID

	cert = x509.load_der_x509_certificate(der)

	def first(name, oid):
		values = name.get_attributes_for_oid(oid)
		return values[0].value if values else ""

	try:
		san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
		names = san.get_values_for_type(x509.DNSName)
	except x509.ExtensionNotFound:
		names = []
	issuer = first(cert.issuer, NameOID.ORGANIZATION_NAME) or first(cert.issuer, NameOID.COMMON_NAME)
	return {
		"subject": first(cert.subject, NameOID.COMMON_NAME),
		"names": names,
		"issuer": issuer,
		"issuer_cn": first(cert.issuer, NameOID.COMMON_NAME),
		"not_before": cert.not_valid_before_utc.replace(tzinfo=None),
		"not_after": cert.not_valid_after_utc.replace(tzinfo=None),
	}


def read_certificate(domain: str, server_ip: str, timeout: float = 6.0, port: int = 443) -> dict[str, Any]:
	"""The certificate the server presents for ``domain`` (connects to the server's IP with SNI)."""
	domain = clean_domain(domain)
	result: dict[str, Any] = {"reachable": False}
	try:
		ctx = ssl.create_default_context()
		ctx.check_hostname = False
		ctx.verify_mode = ssl.CERT_NONE
		with socket.create_connection((server_ip, port), timeout=timeout) as sock:
			with ctx.wrap_socket(sock, server_hostname=domain) as tls:
				der = tls.getpeercert(binary_form=True)
	except (OSError, ssl.SSLError) as exc:
		result["error"] = getattr(exc, "strerror", None) or str(exc)
		return result
	result["reachable"] = True
	try:
		result.update(_parse_der(der))
	except Exception:
		result["error"] = "The certificate could not be read."
		return result
	# Is it trusted by a normal client? A second handshake with full verification.
	try:
		verify = ssl.create_default_context()
		with socket.create_connection((server_ip, port), timeout=timeout) as sock:
			with verify.wrap_socket(sock, server_hostname=domain):
				result["trusted"] = True
	except ssl.SSLCertVerificationError as exc:
		result["trusted"] = False
		result["trust_error"] = exc.verify_message
	except (OSError, ssl.SSLError):
		result["trusted"] = False
	return result


def certificate_status(
	domain: str, server_ip: str, now: dt.datetime | None = None, port: int = 443
) -> dict[str, Any]:
	"""Summarise the served certificate: Issued, Default Certificate, Expiring, Expired or Unreachable."""
	now = now or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
	info = read_certificate(domain, server_ip, port=port)
	if not info.get("reachable"):
		return {
			"status": "Unreachable",
			"message": f"Could not open an HTTPS connection to {server_ip}: {info.get('error', 'unknown error')}.",
		}
	if "not_after" not in info:
		return {"status": "Unreachable", "message": info.get("error", "No certificate was presented.")}
	days = (info["not_after"] - now).days
	out = {
		"issuer": info["issuer"],
		"issuer_cn": info["issuer_cn"],
		"subject": info["subject"],
		"names": info["names"],
		"expires_on": info["not_after"].date().isoformat(),
		"issued_on": info["not_before"].date().isoformat(),
		"days_left": days,
		"trusted": bool(info.get("trusted")),
	}
	domain = clean_domain(domain)
	covers = domain in info["names"] or info["subject"] == domain
	is_le = LETSENCRYPT_ISSUER_HINT in (info["issuer"] or "").lower() or (info["issuer_cn"] or "") in (
		"R3",
		"R10",
		"R11",
		"E5",
		"E6",
		"R12",
		"R13",
		"E7",
		"E8",
	)
	if not covers or "traefik default" in (info["subject"] or "").lower():
		out.update(
			status="Default Certificate",
			message="The server is still presenting its default, self-signed certificate. A Let's Encrypt certificate has not been issued for this domain yet.",
		)
	elif days < 0:
		out.update(status="Expired", message=f"The certificate expired on {out['expires_on']}.")
	elif not out["trusted"]:
		out.update(status="Not Trusted", message="The certificate is not trusted by browsers.")
	elif days <= 14:
		out.update(
			status="Expiring",
			message=f"The certificate expires in {days} days. Traefik renews it automatically 30 days before expiry; if it is still here, check the troubleshooting log.",
		)
	else:
		out.update(
			status="Issued" if is_le else "Issued (other CA)",
			message=f"Valid until {out['expires_on']} ({days} days). Issued by {info['issuer']}.",
		)
	return out


# What Traefik writes about ACME problems, in plain words.
ACME_HINTS = (
	(
		"rate limit",
		"Let's Encrypt rate limit reached. Wait before retrying; too many certificates were requested for this domain.",
	),
	("too many certificates", "Let's Encrypt rate limit reached. Wait before retrying."),
	("connection refused", "Let's Encrypt could not connect to the server. Check that port 443 is open."),
	(
		"timeout during connect",
		"Let's Encrypt timed out connecting to the server. Open port 443 in the firewall.",
	),
	("no valid ip addresses found", "The domain has no DNS record that Let's Encrypt can reach."),
	("nxdomain", "The domain does not exist in DNS yet."),
	(
		"unauthorized",
		"Let's Encrypt could not validate the domain. Check that DNS points to this server and nothing else answers on port 443.",
	),
	("invalid contact", "The certificate email address was rejected. Set a real mailbox."),
	("forbidden domain", "Let's Encrypt refuses this domain name."),
)


def explain_acme_log(lines: list[str]) -> list[dict[str, str]]:
	"""Turn Traefik log lines into short findings."""
	findings, seen = [], set()
	for line in lines:
		low = line.lower()
		for needle, hint in ACME_HINTS:
			if needle in low and hint not in seen:
				seen.add(hint)
				findings.append({"hint": hint, "line": line[:300]})
	return findings
