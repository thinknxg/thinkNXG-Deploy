// Copyright (c) 2026, thinkNXG Technologies and contributors
// For license information, please see license.txt

const RUNNING = [
	'Queued',
	'Checking',
	'Backing Up',
	'Building Image',
	'Deploying',
	'Migrating',
];

frappe.ui.form.on('Site Upgrade', {
	setup(frm) {
		frm.set_query('site', () => ({
			filters: { docstatus: 1, status: 'Deployed', is_custom: 1 },
		}));
	},

	refresh(frm) {
		const running = RUNNING.includes(frm.doc.status);
		frm.set_intro(
			frm.doc.take_backup
				? ''
				: __(
						'No backup will be taken. A failed upgrade cannot be rolled back automatically.',
					),
			'red',
		);

		if (
			!frm.is_new() &&
			['Draft', 'Failed', 'Rolled Back'].includes(frm.doc.status)
		) {
			frm.add_custom_button(__('Run Pre-flight Check'), () =>
				frm
					.call({ method: 'run_checks', doc: frm.doc, freeze: true })
					.then((r) => {
						const report = r.message || {};
						frappe.msgprint({
							title: report.ok ? __('Compatible') : __('Not compatible'),
							indicator: report.ok ? 'green' : 'red',
							message:
								[...(report.errors || []), ...(report.warnings || [])]
									.map((m) => frappe.utils.escape_html(m))
									.join('<br>') || __('All checks passed.'),
						});
						frm.reload_doc();
					}),
			);
			frm
				.add_custom_button(
					__('Start Upgrade'),
					() =>
						frappe.confirm(
							__(
								'Start the upgrade of {0}? The site is put in maintenance mode while it runs.',
								[frm.doc.site],
							),
							() =>
								frm
									.call({ method: 'start', doc: frm.doc })
									.then(() => frm.reload_doc()),
						),
					null,
				)
				.addClass('btn-primary');
		}

		if (frm.doc.status === 'Completed' && frm.doc.backup_path) {
			frm.add_custom_button(__('Roll Back'), () =>
				frappe.confirm(
					__(
						'Restore the previous image and the pre-upgrade backup? Data written after the upgrade will be lost.',
					),
					() =>
						frm
							.call({ method: 'rollback', doc: frm.doc })
							.then(() => frm.reload_doc()),
				),
			);
		}

		if (running && !frm._upgrade_listener) {
			frm._upgrade_listener = true;
			frappe.realtime.on('site_upgrade_progress', (data) => {
				if (data.upgrade === frm.doc.name) frm.reload_doc();
			});
		}
	},

	take_backup(frm) {
		if (!frm.doc.take_backup) frm.set_value('auto_rollback', 0);
		frm.trigger('refresh');
	},
});
