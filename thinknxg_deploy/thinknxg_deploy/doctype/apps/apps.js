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
								? `${__('Framework requirement')}: ${frappe.utils.escape_html(meta.frappe_spec)}`
								: '',
							meta.commit ? `${__('Commit')}: ${meta.commit.slice(0, 12)}` : '',
						]
							.filter(Boolean)
							.join('<br>'),
					});
					frm.reload_doc();
				}),
		);
		if ((frm.doc.repo_url || '').startsWith('ssh://')) setup_ssh_buttons(frm);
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

const esc = (v) => frappe.utils.escape_html(v || '');

function show_public_key(res) {
	frappe.msgprint({
		title: __('Add this deploy key to the repository'),
		indicator: 'green',
		message: `<p>${__('Add the public key below as a read-only deploy key on the repository (for example GitHub: Settings → Deploy keys). The private key is stored encrypted and is never shown.')}</p>
			<pre style="white-space:pre-wrap;word-break:break-all">${esc(res.public_key)}</pre>
			<p>${__('Fingerprint')}: <code>${esc(res.fingerprint)}</code></p>`,
	});
}

function setup_ssh_buttons(frm) {
	const group = __('SSH Deploy Key');
	frm.add_custom_button(
		frm.doc.ssh_key_fingerprint
			? __('Replace with New Key')
			: __('Generate Deploy Key'),
		() => {
			const run = () =>
				frm
					.call({ method: 'generate_deploy_key', doc: frm.doc, freeze: true })
					.then((r) => {
						show_public_key(r.message || {});
						frm.reload_doc();
					});
			if (frm.doc.ssh_key_fingerprint) {
				frappe.confirm(
					__('The current key will stop working for this source. Continue?'),
					run,
				);
			} else run();
		},
		group,
	);
	frm.add_custom_button(
		__('Use Existing Private Key'),
		() => {
			const d = new frappe.ui.Dialog({
				title: __('Use Existing Private Key'),
				fields: [
					{
						fieldname: 'private_key',
						fieldtype: 'Code',
						label: __('Private Key (OpenSSH or PEM, without passphrase)'),
						reqd: 1,
					},
				],
				primary_action_label: __('Save Key'),
				primary_action({ private_key }) {
					frm
						.call({
							method: 'set_deploy_key',
							doc: frm.doc,
							args: { private_key },
							freeze: true,
						})
						.then((r) => {
							d.hide();
							show_public_key(r.message || {});
							frm.reload_doc();
						});
				},
			});
			d.show();
		},
		group,
	);
	frm.add_custom_button(
		__('Fetch Host Keys'),
		() =>
			frm
				.call({ method: 'fetch_host_keys', doc: frm.doc, freeze: true })
				.then((r) => {
					const res = r.message || {};
					frappe.confirm(
						`<p>${__('Compare these fingerprints with the ones published by your Git host before trusting them:')}</p>
					<pre>${esc((res.fingerprints || []).join('\n'))}</pre>
					<p>${__('Pin these host keys?')}</p>`,
						() =>
							frm
								.call({
									method: 'pin_host_keys',
									doc: frm.doc,
									args: { known_hosts: res.known_hosts },
								})
								.then(() => frm.reload_doc()),
					);
				}),
		group,
	);
	if (!frm.doc.ssh_key_fingerprint || !frm.doc.ssh_known_hosts) {
		frm.dashboard.set_headline(
			__(
				'SSH source: generate or add a deploy key and pin the host keys before validating.',
			),
			'orange',
		);
	}
}
