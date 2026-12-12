// Copyright (c) 2026, RareBooks and contributors
// For license information, please see license.txt

// Spec 0034: Confirm and Reject for a Billing Manager, while the status allows them.
frappe.ui.form.on("Books Lipa Namba Payment", {
	refresh(frm) {
		if (frm.is_new() || !frappe.user.has_role("Billing Manager")) {
			return;
		}
		if (["Reported", "Rejected"].includes(frm.doc.status)) {
			frm.add_custom_button(__("Confirm"), () => confirm_payment(frm));
		}
		if (frm.doc.status === "Reported") {
			frm.add_custom_button(__("Reject"), () => reject_payment(frm));
		}
	},
});

async function confirm_payment(frm) {
	// The statement time is read in the shop's own time zone, as the server does (spec 0034, spec 0035 AC-13).
	const { message: site } = await frappe.db.get_value("Books Hosted Site", frm.doc.site, "time_zone");
	const time_zone = (site && site.time_zone) || "Africa/Dar_es_Salaam";
	const dialog = new frappe.ui.Dialog({
		title: __("Confirm Lipa Namba payment {0}", [frm.doc.transaction_id]),
		fields: [
			{
				fieldname: "amount_received",
				fieldtype: "Data",
				label: __("Amount received (TZS)"),
				description: __("Expected {0}", [format_currency(frm.doc.amount_expected, frm.doc.currency, 0)]),
				reqd: 1,
			},
			{
				// Spec 0035 AC-13: plain text, so the browser sends exactly what was typed. A Datetime control
				// would shift it by the Billing Manager's own User time zone before the server reads it.
				fieldname: "paid_on",
				fieldtype: "Data",
				label: __("Payment time on the M-Pesa statement"),
				placeholder: "YYYY-MM-DD HH:mm",
				description: __("In the shop's time zone, {0}", [time_zone]),
				reqd: 1,
				change: () => show_preview(frm, dialog),
			},
			{ fieldname: "preview", fieldtype: "HTML" },
		],
		primary_action_label: __("Confirm"),
		primary_action(values) {
			frappe
				.xcall("rarebooks_control.billing.confirm_lipa_namba", {
					name: frm.doc.name,
					amount_received: values.amount_received,
					paid_on: values.paid_on.trim(),
				})
				.then((result) => {
					dialog.hide();
					frappe.show_alert({
						message: __("Confirmed. Paid until {0}.", [frappe.datetime.str_to_user(result.paid_until)]),
						indicator: "green",
					});
					frm.reload_doc();
				});
		},
	});
	dialog.show();
}

function show_preview(frm, dialog) {
	const paid_on = (dialog.get_value("paid_on") || "").trim();
	const field = dialog.get_field("preview");
	if (!/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(paid_on)) {
		field.$wrapper.empty();
		return;
	}
	frappe
		.xcall("rarebooks_control.billing.preview_lipa_namba", { name: frm.doc.name, paid_on })
		.then((preview) => {
			const lines = [
				__("Confirming sets paid until to {0}.", [frappe.datetime.str_to_user(preview.paid_until)]),
			];
			if (preview.already_ahead) {
				lines.push(__("This site is already paid more than 30 days ahead. Check that this payment is new."));
			}
			field.$wrapper.html(
				lines.map((line) => `<p class="text-muted">${frappe.utils.escape_html(line)}</p>`).join("")
			);
		});
}

function reject_payment(frm) {
	frappe.prompt(
		{ fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1 },
		(values) => {
			frappe
				.xcall("rarebooks_control.billing.reject_lipa_namba", {
					name: frm.doc.name,
					reason: values.reason,
				})
				.then(() => frm.reload_doc());
		},
		__("Reject Lipa Namba payment {0}", [frm.doc.transaction_id]),
		__("Reject")
	);
}
