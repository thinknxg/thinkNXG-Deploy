# Copyright (c) 2026, thinkNXG Technologies and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from thinknxg_deploy import api
from thinknxg_deploy.thinknxg_deploy.doctype.thinknxg_site import thinknxg_site as site_module

OK_PRE = {"ok": True, "checks": [{"key": "dns", "ok": True, "title": "DNS record", "message": "fine"}]}
BAD_PRE = {
	"ok": False,
	"checks": [{"key": "dns", "ok": False, "title": "DNS record", "message": "No A record found."}],
}


def playbook_result(marker, payload):
	import json

	return {
		"status": "success",
		"data": {
			"raw_json": {"plays": [{"tasks": [{"hosts": {"h": {"msg": f"{marker} {json.dumps(payload)}"}}}]}]}
		},
	}


class TestSiteSSL(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.name = "SSL-1"
		frappe.db.delete("thinkNXG Site", {"name": self.name})
		server = frappe.get_all("Server", pluck="name", limit=1)[0]
		frappe.db.set_value("Server", server, "server_ip", "203.0.113.10")
		doc = frappe.get_doc(
			{
				"doctype": "thinkNXG Site",
				"bench_name": "sslone",
				"site_url": "erp.kreatao.com",
				"server_name": server,
				"status": "Deployed",
				"ssl_enabled": 0,
			}
		)
		doc.name = self.name
		doc.db_insert()
		frappe.db.commit()
		self.runs = []
		self.pb = playbook_result("THINKNXG_SSL", {"changed": True, "ssl": True})

		def fake(**kw):
			self.runs.append(kw)
			return self.pb

		p = patch.object(site_module, "run_playbook", fake)
		p.start()
		self.addCleanup(p.stop)
		self.addCleanup(self.cleanup)

	def cleanup(self):
		frappe.set_user("Administrator")
		frappe.db.delete("thinkNXG Site", {"name": self.name})
		frappe.db.delete("Comment", {"reference_doctype": "thinkNXG Site", "reference_name": self.name})
		frappe.db.commit()

	def doc(self):
		return frappe.get_doc("thinkNXG Site", self.name)

	def test_enable_runs_the_playbook_and_records_pending(self):
		with patch.object(site_module.ssl_check, "check_prerequisites", return_value=OK_PRE):
			out = api.set_site_ssl(self.name, 1)
		self.assertEqual(out["status"], "success")
		self.assertEqual(self.runs[0]["playbook_path"], "set_site_ssl.yml")
		self.assertTrue(self.runs[0]["extra_vars"]["ssl_enable"])
		doc = self.doc()
		self.assertEqual(doc.ssl_enabled, 1)
		self.assertEqual(doc.ssl_status, "Pending")

	def test_enable_is_refused_until_the_prerequisites_pass(self):
		with patch.object(site_module.ssl_check, "check_prerequisites", return_value=BAD_PRE):
			out = api.set_site_ssl(self.name, 1)
		self.assertEqual(out["status"], "error")
		self.assertIn("No A record", out["message"])
		self.assertEqual(self.runs, [])
		self.assertEqual(self.doc().ssl_enabled, 0)

	def test_enable_is_refused_for_a_private_domain(self):
		frappe.db.set_value("thinkNXG Site", self.name, "site_url", "shop.acme.local")
		out = api.set_site_ssl(self.name, 1)
		self.assertEqual(out["status"], "error")
		self.assertEqual(self.runs, [])

	def test_disable_does_not_need_the_prerequisites(self):
		frappe.db.set_value("thinkNXG Site", self.name, "ssl_enabled", 1)
		self.pb = playbook_result("THINKNXG_SSL", {"changed": True, "ssl": False})
		out = api.set_site_ssl(self.name, 0)
		self.assertEqual(out["status"], "success")
		self.assertFalse(self.runs[0]["extra_vars"]["ssl_enable"])
		self.assertEqual(self.doc().ssl_status, "Not Enabled")

	def test_a_failed_playbook_leaves_the_setting_unchanged(self):
		self.pb = {"status": "failed", "data": {"stderr": "boom"}}
		with patch.object(site_module.ssl_check, "check_prerequisites", return_value=OK_PRE):
			out = api.set_site_ssl(self.name, 1)
		self.assertEqual(out["status"], "error")
		self.assertEqual(self.doc().ssl_enabled, 0)

	def test_only_deployed_sites_can_change_https(self):
		frappe.db.set_value("thinkNXG Site", self.name, "status", "Stopped")
		out = api.set_site_ssl(self.name, 1)
		self.assertEqual(out["status"], "error")
		self.assertEqual(self.runs, [])

	def test_certificate_check_keeps_a_summary_on_the_site(self):
		info = {
			"status": "Issued",
			"issuer": "Let's Encrypt",
			"expires_on": "2027-03-01",
			"days_left": 76,
			"message": "Valid",
		}
		frappe.db.set_value("thinkNXG Site", self.name, "ssl_enabled", 1)
		with patch.object(site_module.ssl_check, "certificate_status", return_value=info):
			out = api.ssl_check_certificate(self.name)
		self.assertEqual(out["status"], "Issued")
		doc = self.doc()
		self.assertEqual((doc.ssl_status, doc.ssl_issuer), ("Issued", "Let's Encrypt"))
		self.assertEqual(str(doc.ssl_expires_on), "2027-03-01")
		self.assertTrue(doc.ssl_checked_on)

	def test_certificate_check_on_a_site_without_https_says_not_enabled(self):
		info = {"status": "Default Certificate", "message": "default"}
		with patch.object(site_module.ssl_check, "certificate_status", return_value=info):
			out = api.ssl_check_certificate(self.name)
		self.assertEqual(out["status"], "Not Enabled")

	def test_diagnostics_explains_the_log_and_hides_secrets(self):
		log = ["error: too many certificates already issued for erp.kreatao.com"]
		self.pb = playbook_result(
			"THINKNXG_SSL_DIAG",
			{"installed": True, "running": True, "resolver": True, "email": "ops@kreatao.com", "log": log},
		)
		out = api.ssl_diagnostics(self.name)
		self.assertTrue(out["traefik_running"])
		self.assertEqual(out["certificate_email"], "ops@kreatao.com")
		self.assertIn("rate limit", out["findings"][0]["hint"].lower())

	def test_diagnostics_reports_a_missing_traefik(self):
		self.pb = playbook_result(
			"THINKNXG_SSL_DIAG", {"installed": False, "running": False, "resolver": False, "log": []}
		)
		out = api.ssl_diagnostics(self.name)
		self.assertIn("not installed", out["advice"][0].lower())

	def test_a_user_without_write_access_cannot_change_https(self):
		email = "sslread@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "Ssl", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
		frappe.set_user(email)
		try:
			with self.assertRaises(frappe.PermissionError):
				api.set_site_ssl(self.name, 1)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(self.runs, [])

	def test_certificate_email_is_validated_then_applied(self):
		from thinknxg_deploy.thinknxg_deploy.doctype.server import server as server_module

		server = frappe.get_all("Server", pluck="name", limit=1)[0]
		calls = []
		self.pb = playbook_result("THINKNXG_SSL", {"changed": True})

		def fake(**kw):
			calls.append(kw)
			return self.pb

		with patch.object(server_module, "run_playbook", fake):
			bad = api.set_certificate_email(server, "not-an-email")
			good = api.set_certificate_email(server, "ops@kreatao.com")
		self.assertEqual(bad["status"], "error")
		self.assertEqual(len(calls), 1)
		self.assertEqual(calls[0]["playbook_path"], "configure_traefik_resolver.yml")
		self.assertEqual(good["status"], "success")
		self.assertEqual(frappe.db.get_value("Server", server, "traefik_email"), "ops@kreatao.com")
