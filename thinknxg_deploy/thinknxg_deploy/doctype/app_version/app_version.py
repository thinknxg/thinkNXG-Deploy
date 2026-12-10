# Copyright (c) 2026, thinkNXG Technologies and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from thinknxg_deploy.stack.gitrepo import RepoValidationError, parse_repo_url, validate_ref


class AppVersion(Document):
	"""A selectable Frappe framework version (e.g. Frappe Version 16) and its runtime recipe."""

	def validate(self):
		self.scrubbed_version = (self.scrubbed_version or "").strip()
		try:
			validate_ref(self.scrubbed_version)
			if self.frappe_docker_ref:
				validate_ref(self.frappe_docker_ref)
			if self.frappe_docker_repo:
				self.frappe_docker_repo = parse_repo_url(self.frappe_docker_repo, resolve=False).url
		except RepoValidationError as exc:
			frappe.throw(_(str(exc)))

		for field in (
			"base_image_prefix",
			"base_image_tag",
			"default_docker_image",
			"mariadb_image",
			"redis_image",
		):
			value = (self.get(field) or "").strip()
			if value and not _is_safe_image_ref(value):
				frappe.throw(_("{0} contains invalid characters.").format(self.meta.get_label(field)))
			self.set(field, value)

		for line in (self.mariadb_args or "").splitlines():
			if line.strip() and not line.strip().startswith("--"):
				frappe.throw(_("MariaDB arguments must be server options starting with '--'."))

		if self.is_default and not self.enabled:
			frappe.throw(_("The default version must be enabled."))

	def on_update(self):
		if self.is_default:
			frappe.db.set_value(
				"App Version",
				{"name": ("!=", self.name), "is_default": 1},
				"is_default",
				0,
				update_modified=False,
			)


def _is_safe_image_ref(value: str) -> bool:
	import re

	return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}", value))
