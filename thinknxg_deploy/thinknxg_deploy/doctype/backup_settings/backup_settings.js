frappe.ui.form.on('Backup Settings', {
	refresh(frm) {
		frm.add_custom_button(__('Test Connection'), () => {
			frm.call({ method: 'test_connection', doc: frm.doc }).then((r) => {
				const res = r.message || {};
				if (res.ok) {
					frappe.msgprint({
						title: __('Connected'),
						indicator: 'green',
						message: __('Bucket {0} is reachable. Versioning: {1}.', [
							frappe.utils.escape_html(res.bucket),
							frappe.utils.escape_html(res.versioning),
						]),
					});
				} else {
					frappe.msgprint({
						title: __('Connection failed'),
						indicator: 'red',
						message: frappe.utils.escape_html(res.error || ''),
					});
				}
			});
		});
		frm.add_custom_button(__('Show Lifecycle Policy'), () => {
			frm.call({ method: 'lifecycle_policy', doc: frm.doc }).then((r) => {
				frappe.msgprint({
					title: __('Bucket lifecycle policy'),
					message: `<p>${__('Enable versioning on the bucket first, then apply this policy with your provider tools.')}</p><pre>${frappe.utils.escape_html(r.message || '')}</pre>`,
					wide: true,
				});
			});
		});
	},
});
