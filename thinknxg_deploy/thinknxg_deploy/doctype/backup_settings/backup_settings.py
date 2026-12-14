# Copyright (c) 2026, thinkNXG Technologies and contributors
# For license information, please see license.txt

import json

import frappe
from frappe import _
from frappe.model.document import Document

from thinknxg_deploy.backup import s3, service


class BackupSettings(Document):
	def validate(self):
		for field, minimum in (
			("onsite_interval_hours", 1),
			("offsite_interval_hours", 1),
			("onsite_retention", 1),
			("legacy_retention", 1),
			("offsite_retention", 1),
			("retry_attempts", 0),
			("retry_backoff_minutes", 1),
			("min_free_space_mb", 0),
			("stale_after_hours", 1),
			("connect_timeout", 1),
			("upload_timeout", 10),
			("part_size_mb", 5),
			("presign_expiry_minutes", 10),
			("download_link_minutes", 1),
			("noncurrent_version_days", 1),
		):
			if frappe.utils.cint(self.get(field)) < minimum:
				frappe.throw(_("{0} must be at least {1}").format(self.meta.get_label(field), minimum))
		if self.offsite_enabled:
			try:
				service.storage_config(self).validate()
			except s3.StorageError as exc:
				frappe.throw(str(exc))

	def on_update(self):
		service.audit("Settings Changed", detail="Backup Settings saved")
		frappe.cache.delete_value("thinknxg_backup_storage_status")

	@frappe.whitelist()
	def test_connection(self) -> dict:
		frappe.only_for("System Manager")
		try:
			return {"ok": True, **service.get_storage(self).test_connection()}
		except Exception as exc:
			return {"ok": False, "error": service.clean_error(exc, self)}

	@frappe.whitelist()
	def lifecycle_policy(self) -> str:
		"""JSON lifecycle configuration that expires old object versions only."""
		frappe.only_for("System Manager")
		return json.dumps(
			s3.lifecycle_policy(
				self.key_prefix or "backups", frappe.utils.cint(self.noncurrent_version_days) or 30
			),
			indent=2,
		)
