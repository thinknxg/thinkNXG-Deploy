// Copyright (c) 2026, thinkNXG Technologies and contributors
// For license information, please see license.txt

const RUNNING = ['Preparing', 'Cutting Over'];

frappe.ui.form.on('Site Migration', {
	setup(frm) {
		frappe.realtime.on('site_migration_progress', (data) => {
			if (data.migration === frm.doc.name) frm.reload_doc();
		});
	},

	refresh(frm) {
		if (frm.is_new()) return;
		const status = frm.doc.status;
		const hints = {
			Preparing: __(
				'Building the image and the new site. The old site is not affected.',
			),
			'Ready To Cut Over': __(
				'The new site is ready. Cutting over puts the old site in maintenance mode while it is backed up and restored.',
			),
			'Cutting Over': __('Working. The old site is in maintenance mode.'),
			Completed: __(
				'Done. The old bench is stopped and kept; roll back to use it again.',
			),
			Failed: __(
				'Failed. See the log below; the old site was put back in service.',
			),
		};
		if (hints[status]) {
			frm.set_intro(
				hints[status],
				status === 'Failed' ? 'red' : status === 'Completed' ? 'green' : 'blue',
			);
		}
		if (['Failed', 'Rolled Back'].includes(status)) {
			frm.add_custom_button(__('Try Again'), () =>
				frm.call('start_prepare').then(() => frm.reload_doc()),
			);
		}
		if (status === 'Ready To Cut Over') {
			frm
				.add_custom_button(__('Cut Over Now'), () =>
					frappe.confirm(
						__(
							'Put {0} in maintenance mode, move it to {1} and switch the domain?',
							[frm.doc.site_name, frm.doc.new_site],
						),
						() => frm.call('start_cutover').then(() => frm.reload_doc()),
					),
				)
				.addClass('btn-primary');
		}
		if (status === 'Completed') {
			frm.add_custom_button(__('Roll Back to Old Site'), () =>
				frappe.confirm(
					__(
						'Stop the new site and start the old one? Changes made on the new site since the cut-over are not copied back.',
					),
					() => frm.call('roll_back').then(() => frm.reload_doc()),
				),
			);
		}
		if (frm.doc.new_site) {
			frm.add_custom_button(__('Open New Site'), () =>
				frappe.set_route('Form', 'thinkNXG Site', frm.doc.new_site),
			);
		}
		if (RUNNING.includes(status)) {
			setTimeout(() => frm.reload_doc(), 15000);
		}
	},
});
