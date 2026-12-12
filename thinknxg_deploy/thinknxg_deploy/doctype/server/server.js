// Copyright (c) 2025, Venkatesh M and contributors
// For license information, please see license.txt

frappe.ui.form.on('Server', {
	refresh(frm) {
		// avoid duplicate buttons
		if (frm.clear_custom_buttons) frm.clear_custom_buttons();

		// only add action buttons for saved docs
		if (!frm.is_new()) {
			// Show Prepare Server button with option to include Traefik
			if (
				frm.doc.verify_status === 'Verified' ||
				frm.doc.verify_status === 'Prepared'
			) {
				// Only show Prepare when verified or already prepared
				frm
					.add_custom_button(__('Prepare Server'), () => {
						// Check if server is already prepared
						if (frm.doc.verify_status === 'Prepared') {
							frappe.confirm(
								__(
									'This server is already prepared. Do you want to prepare it again?',
								),
								() => {
									// User confirmed - show options dialog
									show_preparation_dialog(frm);
								},
								() => {
									// User cancelled - do nothing
									frappe.show_alert({
										message: __('Preparation cancelled'),
										indicator: 'orange',
									});
								},
							);
						} else {
							// Server is only verified, not prepared yet - show options directly
							show_preparation_dialog(frm);
						}
					})
					.addClass('btn-primary');
			} else {
				// Not verified yet → show Verify button
				frm
					.add_custom_button(__('Verify Server'), () => {
						frm.set_value('verify_status', 'Verifying');
						frappe.call({
							method: 'thinknxg_deploy.utils.ansible_runner.ping_server',
							args: { host: frm.doc.server_ip },
							callback: (r) => {
								if (r?.message) {
									if (r.message.status === 'success') {
										frappe.show_alert({
											message: __('Server verified'),
											indicator: 'green',
										});
									} else {
										frm.set_value('verify_status', 'Failed');
										frappe.show_alert({
											message: __('Verification failed'),
											indicator: 'red',
										});
									}
									frm.reload_doc();
								}
							},
						});
					})
					.addClass('btn-primary');
			}

			if (
				['Verified', 'Prepared', 'Not Prepared'].includes(frm.doc.verify_status)
			) {
				frm.add_custom_button(__('Import Existing Sites'), () =>
					show_site_import_dialog(frm),
				);
			}
			frm.add_custom_button(__('Imported Sites'), () =>
				frappe.set_route('List', 'Imported Site', { server: frm.doc.name }),
			);
		}

		// Render public key HTML & copy handler
		frappe.call({
			method:
				'thinknxg_deploy.thinknxg_deploy.doctype.server.server.get_public_key_html',
			callback: (r) => {
				if (r?.message && frm.fields_dict.public_key) {
					frm.fields_dict.public_key.$wrapper.html(r.message);
					const btn = frm.fields_dict.public_key.$wrapper.find(
						'#copy-public-key-btn',
					);
					btn?.on('click', async () => {
						const text = frm.fields_dict.public_key.$wrapper
							.find('#server-public-key')
							.text();
						try {
							await navigator.clipboard.writeText(text);
						} catch (e) {
							const ta = document.createElement('textarea');
							ta.value = text;
							document.body.appendChild(ta);
							ta.select();
							document.execCommand('copy');
							document.body.removeChild(ta);
						}
						frappe.show_alert({
							message: __('Public key copied'),
							indicator: 'green',
						});
					});
				}
			},
		});
	},
});

// Helper function to show preparation options dialog
function show_preparation_dialog(frm) {
	const d = new frappe.ui.Dialog({
		title: __('Prepare Server'),
		fields: [
			{
				label: 'Preparation Options',
				fieldname: 'preparation_info',
				fieldtype: 'HTML',
				options: `
					<div class="alert alert-info">
						<strong>What will be installed:</strong>
						<ul>
							<li>Docker (if not already installed)</li>
							<li>Docker Compose (if not already installed)</li>
							<li>Traefik (optional - only if enabled below)</li>
						</ul>
						<small>The system will check for existing installations and skip them.</small>
					</div>
				`,
			},
			{
				label: 'Include Traefik',
				fieldname: 'include_traefik',
				fieldtype: 'Check',
				description: 'Also deploy Traefik reverse proxy with SSL support',
				default: 0,
				onchange: () => {
					// Show/hide Traefik fields based on checkbox
					const include = d.get_value('include_traefik');
					d.get_field('traefik_section').df.hidden = !include;
					d.refresh();
				},
			},
			{
				fieldname: 'traefik_section',
				fieldtype: 'Section Break',
				label: 'Traefik Configuration',
				hidden: 1,
			},
			{
				label: 'Domain',
				fieldname: 'traefik_domain',
				fieldtype: 'Data',
				reqd: 0,
				default: frm.doc.traefik_domain || '',
				description: 'Domain for Traefik dashboard (e.g., traefik.example.com)',
			},
			{
				label: 'Email',
				fieldname: 'traefik_email',
				fieldtype: 'Data',
				reqd: 0,
				default: frm.doc.traefik_email || '',
				description: "Email for Let's Encrypt SSL certificates",
			},
			{
				fieldname: 'col_break_1',
				fieldtype: 'Column Break',
			},
			{
				label: 'Username',
				fieldname: 'traefik_username',
				fieldtype: 'Data',
				reqd: 0,
				default: frm.doc.traefik_username || 'admin',
				description: 'Username for Traefik dashboard',
			},
			{
				label: 'Password',
				fieldname: 'traefik_password',
				fieldtype: 'Password',
				reqd: 0,
				default: frm.doc.traefik_password || '',
				description: 'Password for Traefik dashboard',
			},
		],
		primary_action_label: 'Prepare Server',
		primary_action(values) {
			// Validate Traefik fields if Traefik is enabled
			if (values.include_traefik) {
				if (
					!values.traefik_domain ||
					!values.traefik_email ||
					!values.traefik_username ||
					!values.traefik_password
				) {
					frappe.msgprint({
						title: __('Missing Information'),
						indicator: 'orange',
						message: __(
							'Please fill in all Traefik fields: Domain, Email, Username, and Password',
						),
					});
					return;
				}

				// Save Traefik fields to the form
				frm.set_value('traefik_domain', values.traefik_domain);
				frm.set_value('traefik_email', values.traefik_email);
				frm.set_value('traefik_username', values.traefik_username);
				frm.set_value('traefik_password', values.traefik_password);
			}

			d.hide();
			frm.set_value('verify_status', 'Preparing');

			// Show progress message
			frappe.show_alert({
				message: values.include_traefik
					? __('Preparing server with Docker and Traefik...')
					: __('Preparing server with Docker...'),
				indicator: 'blue',
			});

			// Call the unified prepare_server API
			frappe.call({
				method:
					'thinknxg_deploy.thinknxg_deploy.doctype.server.server.prepare_server',
				args: {
					server_name: frm.doc.name,
					include_traefik: values.include_traefik ? 1 : 0,
				},
				freeze: true,
				freeze_message: 'Preparing server, please wait...',
				callback: (r) => {
					console.log(r);
					if (r?.message) {
						if (r.message.status === 200) {
							let message;

							// Show detailed success message
							if (values.include_traefik && r.message.traefik_version) {
								message = `Server prepared successfully!<br>
									Docker: ${r.message.docker_version}<br>
									Compose: ${r.message.compose_version}<br>
									Traefik: ${r.message.traefik_version}<br>
									Domain: ${r.message.traefik_domain}`;
							} else {
								message = `Server prepared successfully!<br>
									Docker: ${r.message.docker_version}<br>
									Compose: ${r.message.compose_version}`;
							}

							frappe.msgprint({
								title: __('Success'),
								indicator: 'green',
								message: __(message),
							});
						} else {
							frappe.msgprint({
								title: __('Failed'),
								indicator: 'red',
								message: __('Server preparation failed'),
							});
						}
						frm.reload_doc();
					}
				},
				error: () => {
					frappe.msgprint({
						title: __('Error'),
						indicator: 'red',
						message: __(
							'Server preparation failed. Check error log for details.',
						),
					});
					frm.reload_doc();
				},
			});
		},
	});

	d.show();
}

const SCAN_METHOD = 'thinknxg_deploy.thinknxg_deploy.doctype.server.server';

// Scan the server for benches thinkNXG Deploy did not deploy and import their sites.
function show_site_import_dialog(frm) {
	const d = new frappe.ui.Dialog({
		title: __('Import Existing Sites from {0}', [frm.doc.name]),
		size: 'extra-large',
		fields: [{ fieldname: 'body', fieldtype: 'HTML' }],
		primary_action_label: __('Import Selected'),
		primary_action() {
			const ids = d.$wrapper
				.find('input.site-pick:checked')
				.map((_i, el) => el.value)
				.get();
			if (!ids.length) {
				frappe.msgprint(__('Select at least one site.'));
				return;
			}
			frappe.call({
				method: `${SCAN_METHOD}.import_sites`,
				args: { server_name: frm.doc.name, ids },
				freeze: true,
				freeze_message: __('Importing sites...'),
				callback: (r) => {
					d.hide();
					frappe.show_alert({
						message: __('{0} site(s) imported', [(r.message || []).length]),
						indicator: 'green',
					});
					frappe.set_route('List', 'Imported Site', { server: frm.doc.name });
				},
			});
		},
		secondary_action_label: __('Scan Again'),
		secondary_action() {
			start_scan();
		},
	});
	const body = d.fields_dict.body.$wrapper;
	let timer = null;
	d.onhide = () => clearTimeout(timer);

	const esc = frappe.utils.escape_html;
	const status = (text, indicator = 'blue') =>
		body.html(`<div class="text-muted" style="padding: 24px 0;">
			<span class="indicator ${indicator}">${text}</span></div>`);

	function render(rows) {
		if (!rows.length) {
			status(__('No benches were found on this server.'), 'orange');
			return;
		}
		const lines = rows.map((r) => {
			const where =
				r.deployment === 'Docker'
					? `${esc(r.compose_project || r.container)}<br><small class="text-muted">${esc(r.docker_image)}</small>`
					: `${esc(r.bench_path)}`;
			let pick = `<input type="checkbox" class="site-pick" value="${esc(r.id)}">`;
			let note = '';
			if (!r.id) {
				pick = '';
				note = r.error ? esc(r.error) : __('No sites on this bench');
			} else if (r.managed_by) {
				pick = '';
				note = __('Managed by thinkNXG Deploy ({0})', [esc(r.managed_by)]);
			} else if (r.imported_as) {
				note = __('Imported as {0}; importing again refreshes it', [
					esc(r.imported_as),
				]);
			} else if (r.site_apps === null) {
				note = __('Site database not reachable: bench apps only');
			}
			const running =
				r.running === true
					? `<span class="indicator green">${__('Running')}</span>`
					: r.running === false
						? `<span class="indicator red">${__('Stopped')}</span>`
						: '';
			const apps =
				r.site_apps === null
					? `${r.bench_apps} ${__('on bench')}`
					: r.site_apps;
			return `<tr>
				<td>${pick}</td>
				<td><b>${esc(r.site || '-')}</b></td>
				<td>${esc(r.deployment)} ${running}</td>
				<td>${where}</td>
				<td>${esc(r.framework_version || '')}</td>
				<td>${apps}</td>
				<td class="text-muted small">${note}</td>
			</tr>`;
		});
		body.html(`
			<p class="text-muted small">${__(
				'Imported sites are listed for reference: their apps, versions and repositories. thinkNXG Deploy does not back up, upgrade, restart or remove them.',
			)}</p>
			<table class="table table-bordered table-sm">
				<thead><tr>
					<th><input type="checkbox" class="site-pick-all"></th>
					<th>${__('Site')}</th><th>${__('Deployment')}</th><th>${__('Bench / Project')}</th>
					<th>${__('Framework')}</th><th>${__('Apps')}</th><th>${__('Note')}</th>
				</tr></thead>
				<tbody>${lines.join('')}</tbody>
			</table>`);
		body.find('.site-pick-all').on('change', function () {
			body.find('input.site-pick').prop('checked', this.checked);
		});
	}

	function poll() {
		frappe.call({
			method: `${SCAN_METHOD}.get_site_scan`,
			args: { server_name: frm.doc.name },
			callback: (r) => {
				const state = r.message || {};
				if (state.status === 'Scanning') {
					timer = setTimeout(poll, 3000);
				} else if (state.status === 'Done') {
					render(state.rows || []);
				} else if (state.status === 'Failed') {
					status(esc(state.error || __('Scan failed')), 'red');
				} else {
					start_scan();
				}
			},
		});
	}

	function start_scan() {
		clearTimeout(timer);
		status(
			__(
				'Scanning the server for benches and sites. This can take a few minutes...',
			),
		);
		frappe.call({
			method: `${SCAN_METHOD}.start_site_scan`,
			args: { server_name: frm.doc.name },
			callback: () => {
				timer = setTimeout(poll, 3000);
			},
		});
	}

	d.show();
	status(__('Loading...'));
	poll();
}
