// Copyright (c) 2025, Venkatesh M and contributors
// For license information, please see license.txt

frappe.ui.form.on('Apps', {
	refresh(frm) {
		if (frm.is_new()) return;
		frm.add_custom_button(__('Validate Repository'), () =>
			frm
				.call({
					method: 'validate_repository',
					doc: frm.doc,
					freeze: true,
					freeze_message: __('Contacting repository…'),
				})
				.then((r) => {
					const res = r.message || {};
					const meta = res.metadata || {};
					frappe.msgprint({
						title: res.ok ? __('Valid') : __('Invalid'),
						indicator: res.ok ? 'green' : 'red',
						message: [
							frappe.utils.escape_html(res.message || ''),
							meta.package
								? `${__('Package')}: ${frappe.utils.escape_html(meta.package)}`
								: '',
							meta.version
								? `${__('Version')}: ${frappe.utils.escape_html(meta.version)}`
								: '',
							meta.frappe_spec
								? `${__('Frappe requirement')}: ${frappe.utils.escape_html(meta.frappe_spec)}`
								: '',
							meta.commit ? `${__('Commit')}: ${meta.commit.slice(0, 12)}` : '',
						]
							.filter(Boolean)
							.join('<br>'),
					});
					frm.reload_doc();
				}),
		);
		if (frm.doc.validation_status === 'Invalid') {
			frm.dashboard.set_headline(
				frappe.utils.escape_html(
					frm.doc.validation_message || __('Repository validation failed'),
				),
				'red',
			);
		}
	},
});
