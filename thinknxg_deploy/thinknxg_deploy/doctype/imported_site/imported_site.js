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
		if (frm.doc.migrated_to) {
			frm.add_custom_button(__('Open New Site'), () =>
				frappe.set_route('Form', 'thinkNXG Site', frm.doc.migrated_to),
			);
		} else {
			frm
				.add_custom_button(__('Migrate to thinkNXG Deploy'), () =>
					show_migrate_dialog(frm),
				)
				.addClass('btn-primary');
		}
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

function show_migrate_dialog(frm) {
	const method =
		'thinknxg_deploy.thinknxg_deploy.doctype.site_migration.site_migration.';
	frappe
		.call({
			method: `${method}check_migration`,
			args: { imported_site: frm.doc.name },
			freeze: true,
			freeze_message: __('Checking {0}...', [frm.doc.site_name]),
		})
		.then((r) => {
			const report = r.message || {};
			const list = (items, color) =>
				(items || [])
					.map(
						(m) =>
							`<li style="color:var(--${color})">${frappe.utils.escape_html(m)}</li>`,
					)
					.join('');
			const d = new frappe.ui.Dialog({
				title: __('Migrate {0} to thinkNXG Deploy', [frm.doc.site_name]),
				size: 'large',
				fields: [
					{
						fieldtype: 'HTML',
						fieldname: 'report',
						options: `<p>${__(
							'A new thinkNXG site is built from the same code, the data is restored into it, and the domain is switched. The old bench is stopped, not deleted.',
						)}</p><ul>${list(report.errors, 'red-500')}${list(report.warnings, 'orange-500')}</ul>
						<p><b>${__('Before you start')}</b></p><ul>${list(report.checklist, 'text-muted')}</ul>`,
					},
					{
						fieldtype: 'Data',
						fieldname: 'final_domain',
						label: __('Domain'),
						default: report.domain,
						reqd: 1,
					},
					{
						fieldtype: 'Data',
						fieldname: 'bench_name',
						label: __('New Bench Name'),
						default: report.suggested_bench,
						reqd: 1,
					},
					{
						fieldtype: 'Check',
						fieldname: 'ssl_enabled',
						label: __("Serve with HTTPS (Let's Encrypt)"),
					},
					{
						fieldtype: 'Check',
						fieldname: 'accept_local_changes',
						label: __('Accept loss of uncommitted app changes'),
					},
					{
						fieldtype: 'Check',
						fieldname: 'understood',
						label: __('I have read the list above'),
						reqd: 1,
					},
				],
				primary_action_label: __('Build the New Site'),
				primary_action(values) {
					if (!report.ok && !values.accept_local_changes) {
						frappe.msgprint(__('Fix the problems in red first.'));
						return;
					}
					frappe
						.call({
							method: `${method}create_migration`,
							args: {
								imported_site: frm.doc.name,
								final_domain: values.final_domain,
								bench_name: values.bench_name,
								ssl_enabled: values.ssl_enabled ? 1 : 0,
								accept_local_changes: values.accept_local_changes ? 1 : 0,
							},
							freeze: true,
						})
						.then((res) => {
							d.hide();
							frappe.set_route('Form', 'Site Migration', res.message.name);
						});
				},
			});
			d.show();
		});
}
