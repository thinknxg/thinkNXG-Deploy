// Copyright (c) 2026, thinkNXG Technologies and contributors
// For license information, please see license.txt

frappe.ui.form.on('Imported Site', {
	refresh(frm) {
		frm.set_intro(
			__(
				'Imported for reference. thinkNXG Deploy does not back up, upgrade, restart or remove this site.',
			),
			'blue',
		);
		if (frm.is_new()) return;
		frm.add_custom_button(__('Scan Again'), () => {
			frm.call('rescan').then(() => {
				frappe.show_alert({
					message: __('Scanning {0}. This page updates when it is done.', [
						frm.doc.server,
					]),
					indicator: 'blue',
				});
				const started = frm.doc.last_scanned_at;
				const check = (tries) => {
					if (tries <= 0) return;
					setTimeout(() => {
						frappe.db
							.get_value('Imported Site', frm.doc.name, 'last_scanned_at')
							.then((r) => {
								if (r.message?.last_scanned_at !== started) frm.reload_doc();
								else check(tries - 1);
							});
					}, 5000);
				};
				check(120);
			});
		});
	},
});
