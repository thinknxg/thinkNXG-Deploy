"""The dashboard shell: every navigation target exists and every icon it names is defined."""

import re
import unittest
from pathlib import Path

from thinknxg_deploy.thinknxg_deploy.utils.overview import SERVER_STATUS, server_status
from thinknxg_deploy.thinknxg_deploy.utils.web import NAV

ROOT = Path(__file__).resolve().parent.parent
WWW = ROOT / "www"


class NavigationTests(unittest.TestCase):
	def test_every_link_has_a_page(self):
		for _group, links in NAV:
			for key, _label, _icon, url in links:
				if url.startswith("/app/"):  # desk page, System Managers only
					continue
				route = url.split("?")[0].strip("/")
				page = WWW / f"{route}.html"
				folder = WWW / route / "index.html"
				self.assertTrue(page.exists() or folder.exists(), f"{key}: no page for {url}")

	def test_icons_are_defined(self):
		macro = (ROOT / "templates/macros/lucide.html").read_text()
		defined = set(re.findall(r'"([a-z0-9-]+)":\s*[\'"]', macro))
		used = {icon for _g, links in NAV for _k, _l, icon, _u in links}
		for html in (ROOT / "templates").rglob("*.html"):
			used |= set(re.findall(r'\bic\("([a-z0-9-]+)"', html.read_text()))
		for html in WWW.rglob("*.html"):
			used |= set(re.findall(r'\bic\("([a-z0-9-]+)"', html.read_text()))
		self.assertEqual(sorted(used - defined), [])


class StatusTests(unittest.TestCase):
	def test_connection_badges(self):
		self.assertEqual(server_status("Verified"), ("Connected", "ok"))
		self.assertEqual(server_status("Failed"), ("Failed", "bad"))
		self.assertEqual(server_status("Not Verified")[0], "Unverified")
		self.assertEqual(server_status(None)[0], "Unverified")
		for label, _cls in SERVER_STATUS.values():
			self.assertIn(label, {"Connected", "Failed", "Pending", "Unverified"})
