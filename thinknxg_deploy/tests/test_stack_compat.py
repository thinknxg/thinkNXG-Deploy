import unittest

from thinknxg_deploy.stack import catalog
from thinknxg_deploy.stack.compat import (
	COMPATIBLE,
	CONDITIONAL,
	INCOMPATIBLE,
	UNKNOWN,
	AppNode,
	DependencyError,
	check_framework_compat,
	newer_tags,
	order_apps,
)
from thinknxg_deploy.stack.gitrepo import AppMetadata
from thinknxg_deploy.stack.planner import plan_stack
from thinknxg_deploy.stack.redact import MASK, redact, redact_obj


def fw(version="16.63.2", title="Frappe Framework"):
	return AppMetadata(
		package="frappe",
		title=title,
		version=version,
		is_framework=True,
		is_frappe_app=True,
		requires_python=">=3.14,<3.15",
	)


def app(package, spec=">=16.0.0,<17.0.0", requires=(), python=None):
	return AppMetadata(
		package=package,
		version="16.1.0",
		frappe_spec=spec,
		required_apps=list(requires),
		is_frappe_app=True,
		requires_python=python,
	)


class TestCompat(unittest.TestCase):
	def test_framework_spec(self):
		self.assertEqual(check_framework_compat(">=16.0.0,<17.0.0", framework_major=16)[0], COMPATIBLE)
		self.assertEqual(check_framework_compat(">=15.0.0,<16.0.0", framework_major=16)[0], INCOMPATIBLE)
		self.assertEqual(check_framework_compat(">=16.60.0,<17.0.0", framework_major=16)[0], CONDITIONAL)
		self.assertEqual(check_framework_compat(None, framework_major=16)[0], UNKNOWN)
		self.assertEqual(
			check_framework_compat(">=16.60.0,<17.0.0", framework_major=16, framework_version="16.63.2")[0],
			COMPATIBLE,
		)
		self.assertEqual(
			check_framework_compat(">=16.60.0,<17.0.0", framework_major=16, framework_version="16.10.0")[0],
			INCOMPATIBLE,
		)

	def test_order_apps_dependencies_first(self):
		order = order_apps(
			[
				AppNode("hrms", ["erpnext"], 20),
				AppNode("custom", ["hrms", "erpnext"], 5),
				AppNode("erpnext", [], 10),
				AppNode("payments", [], 999),
			]
		)
		self.assertEqual(order, ["erpnext", "hrms", "custom", "payments"])

	def test_order_apps_errors(self):
		with self.assertRaises(DependencyError):
			order_apps([AppNode("hrms", ["erpnext"])])
		with self.assertRaises(DependencyError):
			order_apps([AppNode("a", ["b"]), AppNode("b", ["a"])])

	def test_newer_tags(self):
		tags = ["v16.9.1", "v16.10.0", "v17.0.0", "v16.11.0-beta.1", "v15.9.0", "junk"]
		self.assertEqual(newer_tags("v16.9.1", tags), ["v16.10.0"])
		self.assertEqual(newer_tags("v16.9.1", tags, same_major=False), ["v17.0.0", "v16.10.0"])
		self.assertEqual(newer_tags("main", tags), [])


class TestPlanner(unittest.TestCase):
	def test_frappe_erpnext_thinknxg_combinations(self):
		for framework in (fw(title="Frappe Framework"), fw(title="thinkNXG Framework")):
			report = plan_stack(
				framework_major=16,
				framework=framework,
				apps={"ERPNext": app("erpnext")},
				python_version="3.14",
			)
			self.assertTrue(report.ok, report.errors)
			self.assertEqual(report.install_order, ["erpnext"])

	def test_framework_only(self):
		report = plan_stack(framework_major=16, framework=fw(), apps={}, python_version="3.14")
		self.assertTrue(report.ok)
		self.assertEqual(report.install_order, [])

	def test_custom_apps_with_dependencies(self):
		report = plan_stack(
			framework_major=16,
			framework=fw(),
			apps={
				"Custom": app("custom", requires=["hrms"]),
				"HRMS": app("hrms", requires=["erpnext"]),
				"ERPNext": app("erpnext"),
			},
			python_version="3.14",
		)
		self.assertTrue(report.ok, report.errors)
		self.assertEqual(report.install_order, ["erpnext", "hrms", "custom"])

	def test_rejects_framework_fork_as_app_and_version_mismatch(self):
		report = plan_stack(
			framework_major=16, framework=fw("15.80.0"), apps={"thinkNXG": fw()}, python_version="3.14"
		)
		self.assertFalse(report.ok)
		self.assertEqual(len(report.errors), 2)

	def test_rejects_incompatible_and_python_mismatch(self):
		report = plan_stack(
			framework_major=15,
			framework=fw("15.80.0"),
			apps={"ERPNext": app("erpnext", python=">=3.14")},
			python_version="3.11",
		)
		self.assertFalse(report.ok)
		self.assertTrue(any("Python" in e for e in report.errors))

	def test_missing_dependency(self):
		report = plan_stack(
			framework_major=16,
			framework=fw(),
			apps={"HRMS": app("hrms", requires=["erpnext"])},
			python_version="3.14",
		)
		self.assertFalse(report.ok)
		self.assertIn("erpnext", report.errors[0])


class TestCatalog(unittest.TestCase):
	def test_version_16_is_default_and_complete(self):
		v16 = catalog.get_framework_version("version-16")
		self.assertEqual(v16["major"], 16)
		self.assertTrue(v16["is_default"])
		self.assertEqual(catalog.DEFAULT_FRAMEWORK_VERSION, "version-16")
		self.assertEqual(catalog.major_from_version_name("version-16"), 16)
		self.assertIsNone(catalog.major_from_version_name("main"))

	def test_default_sources_for_v16(self):
		names = {s["name"] for s in catalog.get_default_sources("version-16")}
		self.assertEqual(names, {"Frappe", "thinkNXG", "ERPNext"})
		thinknxg = next(s for s in catalog.DEFAULT_APP_SOURCES if s["name"] == "thinkNXG")
		self.assertEqual(thinknxg["repo_url"], "https://github.com/thinknxg/thinkNXG")
		self.assertEqual(thinknxg["refs"]["version-16"], "version-16")


class TestRedact(unittest.TestCase):
	def test_redacts_urls_tokens_and_secret_keys(self):
		text = (
			"cloning https://x-access-token:ghp_abcdefghijklmnopqrstuvwxyz0123@github.com/a/b "
			"APPS_JSON_BASE64=eyJ1cmwiOiJ4In0= admin_password: hunter2 glpat-abcdefghijklmnopqrstu"
		)
		out = redact(text, secrets=["hunter2"])
		self.assertNotIn("ghp_", out)
		self.assertNotIn("eyJ1", out)
		self.assertNotIn("hunter2", out)
		self.assertNotIn("glpat-", out)
		self.assertIn(f"https://{MASK}@github.com/a/b", out)

	def test_redacts_private_keys_but_keeps_ssh_login(self):
		key = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjE=\n-----END OPENSSH PRIVATE KEY-----"
		out = redact(f"failed with {key} cloning ssh://git@github.com/a/b and ssh://u:pw@h.com/x")
		self.assertNotIn("b3BlbnNzaC1rZXktdjE", out)
		self.assertIn("ssh://git@github.com/a/b", out)
		self.assertIn(f"ssh://{MASK}@h.com/x", out)
		# A truncated key (no END line) is still hidden.
		self.assertNotIn("b3Blbn", redact(key.split("-----END")[0]))
		self.assertEqual(redact_obj({"ssh_bundle": '{"hosts": []}'})["ssh_bundle"], MASK)

	def test_redact_obj(self):
		out = redact_obj({"pat_token": "abc", "nested": [{"msg": "https://u:p@h.com/x"}], "n": 1})
		self.assertEqual(out["pat_token"], MASK)
		self.assertEqual(out["nested"][0]["msg"], f"https://{MASK}@h.com/x")
		self.assertEqual(out["n"], 1)
