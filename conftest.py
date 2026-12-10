"""Allow the framework-independent tests to run with plain pytest (no bench).

Inside a bench (``bench run-tests``) the real frappe module is used instead.
"""

import sys
import types

try:  # pragma: no cover - real bench
	import frappe
except ModuleNotFoundError:
	stub = types.ModuleType("frappe")
	stub.whitelist = lambda *a, **k: lambda fn: fn
	stub._ = lambda text, *a, **k: text
	utils = types.ModuleType("frappe.utils")
	user = types.ModuleType("frappe.utils.user")
	user.is_website_user = lambda: False
	sys.modules.update({"frappe": stub, "frappe.utils": utils, "frappe.utils.user": user})
