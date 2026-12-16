import unittest
from typing import ClassVar

from thinknxg_deploy.stack import deployrun as dr


class TestStages(unittest.TestCase):
	def test_order_and_checkpoint(self):
		states = {"validate": "Completed", "prepare": "Completed", "render": "Failed"}
		self.assertEqual(dr.first_open_stage(states), "render")
		self.assertEqual(dr.last_completed_stage(states), "prepare")
		self.assertIsNone(dr.first_open_stage({k: "Completed" for k in dr.STAGE_KEYS}))

	def test_a_gap_does_not_count_as_completed(self):
		self.assertEqual(
			dr.last_completed_stage({"validate": "Completed", "render": "Completed"}), "validate"
		)


class TestResumePlan(unittest.TestCase):
	def done(self, upto):
		return {
			k: ("Completed" if dr.STAGE_KEYS.index(k) <= dr.STAGE_KEYS.index(upto) else "Pending")
			for k in dr.STAGE_KEYS
		}

	GOOD: ClassVar[dict] = {
		"repo_dir": True,
		"pwd_file": True,
		"services_running": ["backend", "db"],
		"site_dir": True,
	}

	def test_keeps_valid_stages(self):
		states, notes = dr.plan_resume(self.done("start"), self.GOOD)
		self.assertEqual(states, self.done("start"))
		self.assertEqual(notes, [])

	def test_resets_from_the_first_stage_whose_result_is_gone(self):
		states, notes = dr.plan_resume(self.done("install"), dict(self.GOOD, pwd_file=False))
		self.assertEqual(states["prepare"], "Completed")
		self.assertEqual(states["render"], "Pending")
		self.assertEqual(states["install"], "Pending")
		self.assertEqual(len(notes), 1)

	def test_stopped_services_rerun_start_and_everything_after(self):
		states, _ = dr.plan_resume(self.done("install"), dict(self.GOOD, services_running=[]))
		self.assertEqual(states["render"], "Completed")
		self.assertEqual(states["start"], "Pending")
		self.assertEqual(states["install"], "Pending")


USER_LOG = """  File "apps/frappe/frappe/modules/utils.py", line 323, in load_doctype_module
    raise ImportError(msg) from e
ImportError: Module import failed for Subcontracting Receipt Supplied Item, the DocType you're trying to open might be deleted.
Error: No module named 'thinknxg_rental.subcontracting.doctype.subcontracting_receipt_supplied_item'
Installing frappe...
Installing erpnext
Installing erpnext...
An error occurred while installing erpnext: Module import failed for Subcontracting Receipt Supplied Item
"""


class TestErrors(unittest.TestCase):
	def test_install_log_names_the_app(self):
		parsed = dr.parse_install_log(USER_LOG)
		self.assertEqual(parsed["app"], "erpnext")
		self.assertIn("erpnext", parsed["error"])

	def test_module_clash_found_and_explained(self):
		conflicts = dr.module_conflicts(
			{
				"erpnext": ["Accounts", "Subcontracting"],
				"thinknxg_rental": ["Subcontracting", "Rental"],
				"frappe": ["Core"],
			}
		)
		self.assertEqual(conflicts, [{"module": "Subcontracting", "apps": ["erpnext", "thinknxg_rental"]}])
		err = dr.classify_error(USER_LOG, conflicts=conflicts, app="erpnext")
		self.assertEqual(err["title"], "Module name clash between apps")
		self.assertFalse(err["recoverable"])
		self.assertIn("erpnext and thinknxg_rental", err["hint"])

	def test_the_same_failure_without_a_scan_still_gets_a_useful_message(self):
		err = dr.classify_error(USER_LOG)
		self.assertIn("module", err["title"].lower())
		self.assertFalse(err["recoverable"])

	def test_recoverable_causes(self):
		for text, word in (
			("Can't connect to MySQL server on 'db'", "database"),
			("OSError: No space left on device", "disk"),
			("Command timed out after 900s", "timed out"),
		):
			err = dr.classify_error(text)
			self.assertTrue(err["recoverable"])
			self.assertIn(word, err["title"].lower())

	def test_unknown_error_is_still_recoverable_with_a_hint(self):
		err = dr.classify_error("something odd")
		self.assertTrue(err["recoverable"])
		self.assertTrue(err["hint"])

	def test_actions(self):
		self.assertEqual(dr.recovery_actions({"recoverable": True}, "Paused")[0], "Retry")
		self.assertNotIn("Retry", dr.recovery_actions({"recoverable": False}, "Failed"))
		self.assertEqual(dr.recovery_actions({}, "Running"), ["Pause", "Cancel"])
		self.assertEqual(dr.recovery_actions({}, "Completed"), [])


if __name__ == "__main__":
	unittest.main()
