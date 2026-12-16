frappe.ui.form.on('thinkNXG Site', {
	refresh(frm) {
		deployment_buttons(frm);
		if (frm.doc.status === 'Not Deployed') {
			frm
				.add_custom_button(__('Prepare for Deployment'), () =>
					call_doc_method(frm, 'prepare_for_deployment'),
				)
				.addClass('btn-default');
		} else if (frm.doc.status === 'Ready To Deploy') {
			frm
				.add_custom_button(__('Deploy Site'), () =>
					call_doc_method(frm, 'deploy_site'),
				)
				.addClass('btn-primary');
		} else if (frm.doc.status === 'Deployed') {
			frm
				.add_custom_button(__('Stop Containers'), () =>
					call_doc_method(frm, 'stop_site'),
				)
				.addClass('btn-danger');
			frm
				.add_custom_button(__('Restart Containers'), () =>
					call_doc_method(frm, 'restart_site'),
				)
				.addClass('btn-warning');
			frm.add_custom_button(
				__('Check Requirements'),
				() => ssl_call(frm, 'ssl_prerequisites'),
				__('HTTPS'),
			);
			frm.add_custom_button(
				__('Check Certificate'),
				() => ssl_call(frm, 'ssl_check_certificate'),
				__('HTTPS'),
			);
			frm.add_custom_button(
				frm.doc.ssl_enabled ? __('Disable HTTPS') : __('Enable HTTPS'),
				() =>
					frappe.confirm(
						frm.doc.ssl_enabled
							? __('Turn HTTPS off? The site will only be reachable over HTTP.')
							: __(
									"Enable HTTPS with a Let's Encrypt certificate? The web service restarts for a few seconds.",
								),
						() =>
							ssl_call(frm, 'set_ssl', { enable: frm.doc.ssl_enabled ? 0 : 1 }),
					),
				__('HTTPS'),
			);
			frm.add_custom_button(
				__('Troubleshoot'),
				() => ssl_call(frm, 'ssl_diagnostics'),
				__('HTTPS'),
			);
			frm
				.add_custom_button(__('Visit Site'), () =>
					window.open(`https://${frm.doc.site_url}`),
				)
				.addClass('btn-info');
			frm.set_intro(
				`The site has been successfully deployed and will soon be accessible at:
        <strong>https://${frm.doc.site_url}</strong>.
        Please note that deployment time may vary depending on the number of applications being installed.
        Typically, the first app becomes available within 5 minutes.
        If the site remains inaccessible after 10 minutes, you are advised to restart the containers.`,
				'yellow',
			);
		} else if (frm.doc.status === 'Stopped') {
			frm
				.add_custom_button(__('Deploy Site'), () =>
					call_doc_method(frm, 'deploy_site'),
				)
				.addClass('btn-primary');
			frm
				.add_custom_button(__('Remove Site'), () => {
					frappe.confirm(
						__(
							'Are you sure you want to remove this site? This action cannot be undone.',
						),
						() => call_doc_method(frm, 'remove_site'),
					);
				})
				.addClass('btn-danger');
		} else if (!frm.doc.ssl_enabled && frm.doc.server_name) {
			frappe.db.get_doc('Server', frm.doc.server_name).then((server) => {
				const ip = server.server_ip || 'localhost';
				frm
					.add_custom_button(__('Visit Site (Insecure)'), () =>
						window.open(`http://${ip}:8080`),
					)
					.addClass('btn-warning');
			});
		} else if (frm.doc.status === 'Failed') {
			frm
				.add_custom_button(__('Retry Deployment'), () =>
					call_doc_method(frm, 'prepare_for_deployment'),
				)
				.addClass('btn-default');
		}

		add_maintenance_buttons(frm);

		// (Re)bind clipboard handlers safely on every refresh
		bind_clipboard_handlers(frm);
	},
});

function bind_clipboard_handlers(frm) {
	const hasCreds = frm.doc.admin_password && frm.doc.username;
	const pwdField = frm.fields_dict.admin_password;
	const userField = frm.fields_dict.username;
	if (!hasCreds || !pwdField || !userField) return;

	// Set labels once per form lifetime
	if (!pwdField._label_patched) {
		pwdField.set_label(
			'Admin Password - <span class="fa fa-clipboard" title="Copy to Clipboard"></span>',
		);
		userField.set_label(
			'Admin Username - <span class="fa fa-clipboard" title="Copy to Clipboard"></span>',
		);
		pwdField._label_patched = true;
		userField._label_patched = true;
	}

	// Always remove old handlers before adding new ones (use event namespaces)
	$(pwdField.label_area)
		.off('click.copy') // prevent duplicates
		.on('click.copy', () => {
			frappe.call({
				method: 'thinknxg_deploy.get_admin_password',
				args: { site_name: frm.doc.name },
				callback: (r) => {
					const val = r?.message;
					if (val) {
						navigator.clipboard
							.writeText(val)
							.then(() =>
								frappe.show_alert(__('Admin password copied to clipboard!')),
							)
							.catch((error) =>
								frappe.show_alert(__('Error copying password: {0}', [error])),
							);
					} else {
						frappe.show_alert(__('Could not retrieve admin password.'));
					}
				},
			});
		});

	$(userField.label_area)
		.off('click.copy')
		.on('click.copy', () => {
			navigator.clipboard
				.writeText(frm.doc.username)
				.then(() => frappe.show_alert(__('Username copied to clipboard!')))
				.catch((error) =>
					frappe.show_alert(__('Error copying username: {0}', [error])),
				);
		});
}

function call_doc_method(frm, method_name) {
	if (!frm.doc.name) {
		frappe.msgprint(__('Please save the document before calling this action.'));
		return;
	}

	const actionLabels = {
		prepare_for_deployment: __('Prepare for Deployment'),
		deploy_site: __('Deploy Site'),
		stop_site: __('Stop Containers'),
		remove_site: __('Remove Site'),
	};
	const actionLabel = actionLabels[method_name] || method_name;
	frappe.show_alert(
		{ message: __('Processing: {0}', [actionLabel]), indicator: 'blue' },
		3,
	);

	frm
		.call(method_name)
		.then((r) => {
			const msg = r?.message || {};
			const display =
				typeof msg === 'string'
					? msg
					: msg.job_id || msg.message || JSON.stringify(msg);
			frappe.show_alert(
				{ message: __('Result: {0}', [display]), indicator: 'green' },
				6,
			);
			frm.reload_doc();
		})
		.catch((err) => {
			console.error(err);
			frappe.msgprint(err?.message || __('Server call failed'));
		});
}

function add_maintenance_buttons(frm) {
	if (frm.doc.docstatus !== 1) return;
	const group = __('Maintenance');

	if (['Build Failed'].includes(frm.doc.status) && frm.doc.custom_image) {
		frm.add_custom_button(
			__('Rebuild Image'),
			() =>
				frappe
					.xcall(
						'thinknxg_deploy.thinknxg_deploy.doctype.thinknxg_site.thinknxg_site.rebuild_custom_image_for_site',
						{ site_name: frm.doc.name },
					)
					.then((r) => {
						frappe.show_alert(r.message || __('Rebuild queued'));
						frm.reload_doc();
					}),
			group,
		);
	}

	if (frm.doc.status !== 'Deployed') return;

	frm.add_custom_button(
		__('Check for Updates'),
		() =>
			frm
				.call({ method: 'check_for_updates', doc: frm.doc, freeze: true })
				.then((r) => {
					const res = r.message || {};
					const rows = (res.apps || [])
						.map(
							(a) =>
								`<tr><td>${frappe.utils.escape_html(a.app_name)}</td><td>${frappe.utils.escape_html(a.ref || '')}</td>` +
								`<td>${a.error ? frappe.utils.escape_html(a.error) : a.update_available ? __('Update available') + (a.ref_type === 'Tag' ? ` → ${frappe.utils.escape_html(a.latest_ref)}` : '') : __('Up to date')}</td></tr>`,
						)
						.join('');
					frappe.msgprint({
						title: res.updates_available
							? __('Updates available')
							: __('Up to date'),
						message: `<table class="table table-sm"><tr><th>${__('App')}</th><th>${__('Ref')}</th><th>${__('Status')}</th></tr>${rows}</table>`,
						wide: true,
					});
					frm.reload_doc();
				}),
		group,
	);

	frm.add_custom_button(
		__('Refresh Installed Versions'),
		() =>
			frm
				.call({
					method: 'refresh_installed_versions',
					doc: frm.doc,
					freeze: true,
				})
				.then(() => frm.reload_doc()),
		group,
	);

	if (frm.doc.status === 'Deployed') {
		frm.add_custom_button(
			__('Migrate Now'),
			() => {
				const d = new frappe.ui.Dialog({
					title: __('Migrate {0}', [frm.doc.site_url]),
					fields: [
						{
							fieldtype: 'HTML',
							options: `<p>${__('Runs bench migrate and clears the cache. The site is in maintenance mode while it runs.')}</p>`,
						},
						{
							fieldname: 'take_backup',
							fieldtype: 'Check',
							label: __('Take a backup first'),
							default: 1,
						},
						{
							fieldname: 'restart',
							fieldtype: 'Check',
							label: __('Restart the application containers afterwards'),
							default: 1,
						},
					],
					primary_action_label: __('Migrate'),
					primary_action: (v) => {
						d.hide();
						frm
							.call({ method: 'migrate_now', doc: frm.doc, args: v })
							.then(() => {
								frappe.show_alert({
									message: __('Migrate queued'),
									indicator: 'blue',
								});
								poll_migrate(frm);
							});
					},
				});
				d.show();
			},
			group,
		);
		frm.call({ method: 'migrate_status', doc: frm.doc }).then((r) => {
			if (r.message && r.message.status === 'Running') poll_migrate(frm);
		});
	}

	frm.add_custom_button(
		__('Back Up Now'),
		() =>
			frm
				.call({ method: 'backup_now', doc: frm.doc })
				.then(() => frappe.show_alert(__('Backup queued'))),
		group,
	);

	if (frm.doc.is_custom && frm.doc.custom_image) {
		frm.add_custom_button(
			__('Upgrade'),
			() =>
				frm.call({ method: 'create_upgrade', doc: frm.doc }).then((r) => {
					if (r.message) frappe.set_route('Form', 'Site Upgrade', r.message);
				}),
			group,
		);
	}
}

function poll_migrate(frm) {
	clearInterval(frm._migrate_timer);
	frm._migrate_timer = setInterval(() => {
		frm.call({ method: 'migrate_status', doc: frm.doc }).then((r) => {
			const st = r.message || {};
			if (st.status === 'Running') return;
			clearInterval(frm._migrate_timer);
			if (st.status === 'Done') {
				frappe.show_alert({
					message: __('Migrate finished'),
					indicator: 'green',
				});
			} else if (st.status === 'Failed') {
				frappe.msgprint({
					title: __('Migrate failed'),
					message: frappe.utils.escape_html(st.error || ''),
					indicator: 'red',
				});
			}
		});
	}, 4000);
}

function ssl_call(frm, method, args) {
	frappe.call({
		method: 'run_doc_method',
		args: { docs: frm.doc, method, args: args || {} },
		freeze: true,
		callback: (r) => {
			const m = r.message || {};
			let text = m.message || '';
			if (m.checks) {
				text = m.checks
					.map(
						(c) =>
							`${c.ok ? '✔' : '✘'} <b>${frappe.utils.escape_html(c.title)}</b>: ${frappe.utils.escape_html(c.message)}`,
					)
					.join('<br>');
			} else if (m.findings || m.advice) {
				text =
					[...(m.advice || []), ...(m.findings || []).map((f) => f.hint)]
						.map((t) => frappe.utils.escape_html(t))
						.join('<br>') ||
					__('No certificate problems were found in the recent Traefik log.');
			} else if (m.status === 'success') {
				text = __('Done.');
			}
			frappe.msgprint({
				title: __('HTTPS'),
				message: text || frappe.utils.escape_html(m.status || ''),
				indicator: m.status === 'error' || m.ok === false ? 'red' : 'green',
			});
			frm.reload_doc();
		},
	});
}

function deployment_buttons(frm) {
	if (frm.is_new() || frm.doc.__islocal) return;
	const api = 'thinknxg_deploy.api.deployment_';
	const group = __('Deployment');
	const call = (args) =>
		frappe.call({ method: `${api}action`, type: 'POST', args }).then((res) => {
			const m = res.message || {};
			frappe.show_alert({
				message: m.message || __('Done'),
				indicator: m.status === 'error' ? 'red' : 'green',
			});
			frm.reload_doc();
		});
	if (frm.doc.status !== 'Deploying') {
		frm.add_custom_button(
			__('Fresh Redeploy'),
			() =>
				frappe.confirm(
					__(
						'Run a fresh redeployment? Each step is checked and only missing work is done. Existing data is not deleted.',
					),
					() => call({ action: 'redeploy', site: frm.doc.name, mode: 'Fresh' }),
				),
			group,
		);
	}
	frappe
		.call({ method: `${api}history`, args: { site: frm.doc.name } })
		.then((r) => {
			const runs = Array.isArray(r.message) ? r.message : [];
			if (!runs.length) return;
			const last = runs[0];
			frm.add_custom_button(
				__('Deployment Timeline'),
				() => frappe.set_route('Form', 'Deployment Run', last.name),
				group,
			);
			if (['Failed', 'Paused', 'Interrupted'].includes(last.status)) {
				frm.add_custom_button(
					__('Resume Deployment'),
					() => call({ action: 'resume', run: last.name }),
					group,
				);
				frm.set_intro(
					__(
						'The last deployment stopped at: {0}. Open the deployment timeline for the cause and how to continue.',
						[last.current_stage || ''],
					),
					'red',
				);
			}
			if (
				['Running', 'Retrying', 'Queued'].includes(last.status) &&
				last.recovery_status !== 'Ready to deploy'
			) {
				frm.add_custom_button(
					__('Pause Deployment'),
					() => call({ action: 'pause', run: last.name }),
					group,
				);
			}
		});
}
