# Copyright (c) 2025, Venkatesh M and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from thinknxg_deploy.stack import catalog
from thinknxg_deploy.stack.gitrepo import (
	GitOperationError,
	RepoValidationError,
	scrub_app_name,
	validate_app_name,
	validate_ref,
)
from thinknxg_deploy.stack.redact import redact
from thinknxg_deploy.thinknxg_deploy.utils import sources

_REPO_FIELDS = ("repo_url", "branch", "ref_type", "is_public", "pat_token", "auth_username")


class Apps(Document):
	"""A Frappe application source: any Git repository on any host.

	Ownership of the repository is recorded for information only; whether an
	app can be installed is decided by the metadata detected from the
	repository (see ``validate_repository``) and the compatibility checks run
	before every build.
	"""

	def validate(self):
		self.app_name = (self.app_name or "").strip()
		# DNS / private-network checks are skipped only for trusted seed data.
		repo = sources.parse_app_repo(self, resolve=not self.flags.skip_dns_check)
		self.repo_url = repo.url
		self.git_host, self.repository_owner, self.repository_name = repo.host, repo.owner, repo.name

		if not self.branch and repo.ref_hint:
			self.branch = repo.ref_hint
		try:
			self.branch = validate_ref(self.branch)
			for row in self.get("version_refs") or []:
				row.ref = validate_ref(row.ref)
			if self.scrubbed_name:
				self.scrubbed_name = validate_app_name(scrub_app_name(self.scrubbed_name))
		except RepoValidationError as exc:
			frappe.throw(_(str(exc)))

		self._validate_unique_version_refs()

		self.is_framework = int(self.scrubbed_name == "frappe")
		if self.is_framework:
			self.app_category = catalog.CATEGORY_FRAMEWORK
		elif self.app_category == catalog.CATEGORY_FRAMEWORK:
			frappe.throw(_("Only repositories providing the 'frappe' package can be framework sources."))
		self.frappe = int(self.app_category in (catalog.CATEGORY_FRAMEWORK, catalog.CATEGORY_FRAPPE))

		if not self.is_public and not self.pat_token:
			frappe.throw(_("An access token is required for private repositories."))
		if (
			self.auth_username
			and not self.auth_username.replace("-", "").replace("_", "").replace(".", "").isalnum()
		):
			frappe.throw(_("Username contains invalid characters."))

		if not self.is_new() and any(self.has_value_changed(f) for f in _REPO_FIELDS):
			self.validation_status = "Not Validated"

	def _validate_unique_version_refs(self):
		seen = set()
		for row in self.get("version_refs") or []:
			if row.frappe_version in seen:
				frappe.throw(_("Row {0}: duplicate reference for {1}.").format(row.idx, row.frappe_version))
			seen.add(row.frappe_version)

	@frappe.whitelist()
	def validate_repository(self, ref: str | None = None):
		"""Contact the repository and detect the app's metadata."""
		self.check_permission("write")
		try:
			meta = sources.inspect_app(self, ref=ref)
		except (GitOperationError, RepoValidationError) as exc:
			return {"ok": False, "message": redact(str(exc))}
		self.reload()
		return {
			"ok": meta.is_frappe_app,
			"message": _("Valid Frappe application") if meta.is_frappe_app else _("Not a Frappe application"),
			"metadata": meta.as_dict(),
		}
