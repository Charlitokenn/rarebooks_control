// Copyright (c) 2026, RareBooks and contributors
// For license information, please see license.txt

// Spec 0034: Confirm and Reject for a Billing Manager, while the status allows them. Spec 0053: the billing period
// and months, which the server prices again on save.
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
	billing_period(frm) {
		// The server sets the same months (spec 0053 AC-8).
		frm.set_value("months", frm.doc.billing_period === "Yearly" ? 12 : 1);
	},
});

// "105,000" as the number the server reads, or null when it isn't whole shillings.
function whole_amount(text) {
	const plain = String(text || "").replace(/[,\s]/g, "");
	return /^\d+(\.0+)?$/.test(plain) ? Number(plain) : null;
}

function show_amount_check(dialog, record) {
	const amount = whole_amount(dialog.get_value("amount_received"));
	const differs = amount !== null && amount !== Number(record.amount_expected);
	dialog.set_df_property("difference_reason", "hidden", differs ? 0 : 1);
	dialog.set_df_property("difference_reason", "reqd", differs ? 1 : 0);
	const field = dialog.get_field("difference");
	if (!differs) {
		field.$wrapper.empty();
		return;
	}
	const line = __("Received {0}, but {1} is expected. Write why you confirm it anyway.", [
		format_currency(amount, record.currency, 0),
		format_currency(record.amount_expected, record.currency, 0),
	]);
	field.$wrapper.html(`<p class="text-warning">${frappe.utils.escape_html(line)}</p>`);
}

async function confirm_payment(frm) {
	if (frm.is_dirty()) {
		frappe.msgprint(__("Save your changes first, then confirm."));
		return;
	}
	// Another tab may have changed the period or the months, and so the expected amount (spec 0053 AC-9).
	await frm.reload_doc();
	const record = frm.doc;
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
				description: __("Expected {0}", [format_currency(record.amount_expected, record.currency, 0)]),
				reqd: 1,
				change: () => show_amount_check(dialog, record),
			},
			{ fieldname: "difference", fieldtype: "HTML" },
			{
				fieldname: "difference_reason",
				fieldtype: "Small Text",
				label: __("Reason for the different amount"),
				hidden: 1,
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
					difference_reason: values.difference_reason || null,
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
