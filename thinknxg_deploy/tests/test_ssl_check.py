import datetime as dt
import re
import socket
import ssl
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from thinknxg_deploy.stack import ssl_check

PLAYBOOKS = Path(__file__).parents[1] / "thinknxg_deploy/utils/ansible/playbooks"
TEMPLATE = Path(__file__).parents[1] / "thinknxg_deploy/utils/ansible/templates/stack-compose.yml.j2"


@pytest.mark.parametrize(
	"domain,ok",
	[
		("erp.example.com", True),
		("a.b.c.example.co.uk", True),
		("ERP.Example.com.", True),
		("localhost", False),
		("site.local", False),
		("shop.acme.test", False),
		("10.0.0.5", False),
		("*.example.com", False),
		("", False),
		("-bad.example.com", False),
		("under_score.example.com", False),
	],
)
def test_domain_validation(domain, ok):
	assert (ssl_check.validate_domain(domain) is None) is ok


@pytest.mark.parametrize(
	"email,ok",
	[
		("ops@kreatao.com", True),
		("a.b+c@sub.example.co", True),
		("nope", False),
		("x@y", False),
		("", False),
		("me@example.com", False),
	],
)
def test_email_validation(email, ok):
	assert (ssl_check.validate_email(email) is None) is ok


def _listener():
	srv = socket.socket()
	srv.bind(("127.0.0.1", 0))
	srv.listen(5)
	return srv, srv.getsockname()[1]


def test_port_check_open_and_closed():
	srv, port = _listener()
	try:
		assert ssl_check.check_port("127.0.0.1", port, "x", 1)["ok"]
	finally:
		srv.close()
	out = ssl_check.check_port("127.0.0.1", port, "x", 1)
	assert not out["ok"] and "firewall" in out["message"]


def _resolve(ips):
	return lambda *a, **k: [(socket.AF_INET, 0, 0, "", (ip, 0)) for ip in ips]


def test_dns_matches_mismatch_and_missing():
	with patch.object(ssl_check.socket, "getaddrinfo", _resolve(["203.0.113.5"])):
		assert ssl_check.check_dns("erp.example.com", "203.0.113.5")["ok"]
		bad = ssl_check.check_dns("erp.example.com", "203.0.113.9")
		assert not bad["ok"] and "203.0.113.5" in bad["message"]
	with patch.object(ssl_check.socket, "getaddrinfo", _resolve(["203.0.113.5", "198.51.100.1"])):
		assert not ssl_check.check_dns("erp.example.com", "203.0.113.5")[
			"ok"
		]  # a second A record breaks validation
	with patch.object(ssl_check.socket, "getaddrinfo", side_effect=socket.gaierror):
		assert "No A record" in ssl_check.check_dns("erp.example.com", "203.0.113.5")["message"]


def test_prerequisites_never_connect_to_a_resolved_address():
	"""Ports are tested on the server's own IP, so DNS cannot aim the checks at an internal host."""
	seen = []
	with (
		patch.object(ssl_check.socket, "getaddrinfo", _resolve(["127.0.0.1"])),
		patch.object(ssl_check, "_tcp_open", lambda ip, port, t: (seen.append((ip, port)) or True, "")),
	):
		out = ssl_check.check_prerequisites("erp.example.com", "203.0.113.5")
	assert {ip for ip, _ in seen} == {"203.0.113.5"} and {p for _, p in seen} == {80, 443}
	assert not out["ok"]  # DNS points elsewhere


def test_prerequisites_reject_a_bad_domain_without_network():
	with patch.object(ssl_check.socket, "getaddrinfo", side_effect=AssertionError("no lookup")):
		assert not ssl_check.check_prerequisites("site.local", "203.0.113.5")["ok"]


def _make_cert(domain, issuer_o, issuer_cn, days_from=-10, days_to=80, san=True):
	key = ec.generate_private_key(ec.SECP256R1())
	now = dt.datetime.now(dt.timezone.utc)
	subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domain)])
	issuer = x509.Name(
		[
			x509.NameAttribute(NameOID.ORGANIZATION_NAME, issuer_o),
			x509.NameAttribute(NameOID.COMMON_NAME, issuer_cn),
		]
	)
	builder = (
		x509.CertificateBuilder()
		.subject_name(subject)
		.issuer_name(issuer)
		.public_key(key.public_key())
		.serial_number(x509.random_serial_number())
		.not_valid_before(now + dt.timedelta(days=days_from))
		.not_valid_after(now + dt.timedelta(days=days_to))
	)
	if san:
		builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(domain)]), critical=False)
	return key, builder.sign(key, hashes.SHA256())


def _serve(tmp_path, key, cert):
	crt, k = tmp_path / "c.pem", tmp_path / "k.pem"
	crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
	k.write_bytes(
		key.private_bytes(
			serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
		)
	)
	ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
	ctx.load_cert_chain(crt, k)
	srv, port = _listener()
	srv.settimeout(5)

	def run():
		for _ in range(2):
			try:
				conn, _a = srv.accept()
				try:
					with ctx.wrap_socket(conn, server_side=True):
						pass
				except (ssl.SSLError, OSError):
					pass
			except OSError:
				break

	threading.Thread(target=run, daemon=True).start()
	return srv, port


@pytest.mark.parametrize(
	"kwargs,expect",
	[
		({}, "Not Trusted"),  # a self-made chain is not trusted, which is exactly what we want to flag
		({"days_to": 5}, "Not Trusted"),
		({"days_to": -2, "days_from": -90}, "Expired"),
	],
)
def test_certificate_status_flags_untrusted_and_expired(tmp_path, kwargs, expect):
	key, cert = _make_cert("erp.example.com", "Let's Encrypt", "R11", **kwargs)
	srv, port = _serve(tmp_path, key, cert)
	try:
		out = ssl_check.certificate_status("erp.example.com", "127.0.0.1", port=port)
	finally:
		srv.close()
	assert out["status"] == expect
	assert out["issuer"] == "Let's Encrypt"


def test_certificate_status_default_certificate(tmp_path):
	key, cert = _make_cert("TRAEFIK DEFAULT CERT", "Traefik", "TRAEFIK DEFAULT CERT", san=False)
	srv, port = _serve(tmp_path, key, cert)
	try:
		out = ssl_check.certificate_status("erp.example.com", "127.0.0.1", port=port)
	finally:
		srv.close()
	assert out["status"] == "Default Certificate"


def test_certificate_status_issued_expiring_with_trust_mocked():
	info = {
		"reachable": True,
		"subject": "erp.example.com",
		"names": ["erp.example.com"],
		"issuer": "Let's Encrypt",
		"issuer_cn": "R11",
		"not_before": dt.datetime(2026, 12, 1),
		"not_after": dt.datetime(2027, 3, 1),
		"trusted": True,
	}
	with patch.object(ssl_check, "read_certificate", lambda *a, **k: dict(info)):
		ok = ssl_check.certificate_status("erp.example.com", "1.2.3.4", now=dt.datetime(2026, 12, 15))
		soon = ssl_check.certificate_status("erp.example.com", "1.2.3.4", now=dt.datetime(2027, 2, 20))
		other = ssl_check.certificate_status("other.example.com", "1.2.3.4", now=dt.datetime(2026, 12, 15))
	assert ok["status"] == "Issued" and ok["days_left"] == 76
	assert soon["status"] == "Expiring"
	assert other["status"] == "Default Certificate"  # the certificate does not cover this domain


def test_unreachable_server():
	srv, port = _listener()
	srv.close()
	out = ssl_check.certificate_status("erp.example.com", "127.0.0.1", port=port)
	assert out["status"] == "Unreachable"


def test_acme_log_is_explained():
	findings = ssl_check.explain_acme_log(
		[
			'level=error msg="Unable to obtain ACME certificate" error="acme: error: 429 :: urn:ietf:params:acme:error:rateLimited :: too many certificates (5) already issued"',
			"time=... Connection refused ... ",
		]
	)
	hints = " ".join(f["hint"] for f in findings)
	assert "rate limit" in hints.lower() and "port 443" in hints


def test_ssl_playbook_regex_matches_every_label_the_template_adds():
	"""If the template's HTTPS labels change, the playbook that adds and removes them must follow."""
	pb = yaml.safe_load((PLAYBOOKS / "set_site_ssl.yml").read_text())[0]
	regex = re.compile(pb["vars"]["ssl_lines_re"])
	block = TEMPLATE.read_text().split("{% if ssl_enabled | int == 1 %}")[1].split("{% endif %}")[0]
	labels = [ln for ln in block.splitlines() if ln.strip()]
	assert len(labels) == 6
	matched = [ln for ln in labels if regex.match(ln)]
	# redirect scheme, http middleware, https rule/entrypoints/tls/certresolver = 6 lines
	assert len(matched) == 6, [ln for ln in labels if ln not in matched]
	# and it must never touch the plain HTTP router lines
	for keep in (
		"      - traefik.http.routers.${ROUTER}-http.rule=Host(${SITES:?No sites set})",
		"      - traefik.http.routers.${ROUTER}-http.entrypoints=http",
		"      - traefik.enable=true",
	):
		assert not regex.match(keep)
