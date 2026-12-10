// Copyright (c) 2026, thinkNXG Technologies and contributors
// For license information, please see license.txt

frappe.ui.form.on('App Catalog Source', {
	refresh(frm) {
		if (frm.is_new()) return;
		const busy = ['Queued', 'Running'].includes(frm.doc.sync_status);
		if (frm.doc.enabled && !busy) {
			frm.add_custom_button(__('Sync Now'), () =>
				frm.call({ method: 'sync_now', doc: frm.doc }).then(() => {
					frappe.show_alert({ message: __('Sync queued'), indicator: 'blue' });
					frm.reload_doc();
				}),
			);
		}
		if (busy) {
			frm.dashboard.set_headline(
				__('Sync in progress. Refresh to see the result.'),
				'blue',
			);
		}
		frm.add_custom_button(__('Imported Apps'), () =>
			frappe.set_route('List', 'Apps', { catalog_source: frm.doc.name }),
		);
	},
	provider(frm) {
		const hosts = {
			GitHub: 'github.com',
			GitLab: 'gitlab.com',
			Bitbucket: 'bitbucket.org',
		};
		if (hosts[frm.doc.provider]) frm.set_value('host', hosts[frm.doc.provider]);
	},
});
