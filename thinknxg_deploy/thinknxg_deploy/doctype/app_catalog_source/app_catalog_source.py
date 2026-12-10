# Copyright (c) 2026, thinkNXG Technologies and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from thinknxg_deploy.stack import discovery
from thinknxg_deploy.thinknxg_deploy.utils import catalog_sync, sources


class AppCatalogSource(Document):
	"""A Git organisation whose Frappe apps are imported into the catalog."""

	def validate(self):
		self.source_name = (self.source_name or "").strip()
		try:
			spec = discovery.validate_spec(
				catalog_sync.spec_of(self),
				allow_private_hosts=sources.allow_private_hosts(),
				resolve=not self.flags.skip_dns_check,
			)
		except discovery.DiscoveryError as exc:
			frappe.throw(_(str(exc)), title=_("Invalid Catalog Source"))
		self.host, self.namespace = spec.host, spec.namespace
		if self.include_private and not self.access_token:
			frappe.throw(_("An access token is required to include private repositories."))
		if (
			self.auth_username
			and not self.auth_username.replace("-", "").replace("_", "").replace(".", "").isalnum()
		):
			frappe.throw(_("Username contains invalid characters."))

	@frappe.whitelist()
	def sync_now(self):
		self.check_permission("write")
		if not self.enabled:
			frappe.throw(_("Enable the source first."))
		catalog_sync.enqueue_sync(self.name)
		return {"queued": True}
