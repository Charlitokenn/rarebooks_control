# Copyright (c) 2026, RareBooks and contributors
# For license information, please see license.txt

import re

import frappe
from frappe import _
from frappe.model.document import Document

from rarebooks_control.signing import utc_now

SITE = "Books Hosted Site"
REFERENCE_PATTERN = re.compile(r"^[A-Z0-9]{8,12}$")
# Changed only by `billing` and `api.report_lipa_namba`, which set `flags.lipa_namba_write` (spec 0034 AC-10, AC-12).
GUARDED_FIELDS = (
	"status",
	"source",
	"plan",
	"currency",
	"amount_expected",
	"reported_on",
	"amount_received",
	"paid_on",
	"payment_event",
	"confirmed_by",
	"confirmed_on",
	"reject_reason",
)


def normalize_reference(value) -> str | None:
	"""The M-Pesa transaction ID trimmed and uppercased, or None when it isn't one (spec 0034 AC-7)."""
	reference = value.strip().upper() if isinstance(value, str) else ""
	return reference if REFERENCE_PATTERN.match(reference) else None


class BooksLipaNambaPayment(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amount_expected: DF.Currency
		amount_received: DF.Currency
		confirmed_by: DF.Link | None
		confirmed_on: DF.Datetime | None
		currency: DF.Data | None
		paid_on: DF.Datetime | None
		payment_event: DF.Link | None
		plan: DF.Link
		reject_reason: DF.SmallText | None
		reported_on: DF.Datetime
		site: DF.Link
		source: DF.Literal["Page", "Desk"]
		status: DF.Literal["Reported", "Confirmed", "Rejected"]
		transaction_id: DF.Data
	# end: auto-generated types

	def validate(self):
		reference = normalize_reference(self.transaction_id)
		if not reference:
			frappe.throw(_("The transaction ID must be 8 to 12 letters and numbers."))
		self.transaction_id = reference
		if self.is_new():
			self.set_report_values()
		elif not self.flags.lipa_namba_write:
			changed = [field for field in GUARDED_FIELDS if self.has_value_changed(field)]
			if changed:
				frappe.throw(_("Use the Confirm and Reject buttons to change a Lipa Namba payment."))

	def set_report_values(self):
		"""A new record is `Reported`, priced at the site's ClickPesa Yearly plan now (spec 0034 AC-7, AC-13).

		One made in desk is `Desk`; only the report endpoint makes a `Page` one.
		"""
		from rarebooks_control.api import plan_for

		if not self.flags.lipa_namba_write:
			self.source = "Desk"
		self.status = "Reported"
		self.reported_on = utc_now()
		for field in ("amount_received", "paid_on", "payment_event", "confirmed_by", "confirmed_on"):
			self.set(field, None)
		self.reject_reason = None
		plan = plan_for(frappe.get_doc(SITE, self.site), "ClickPesa", "Yearly")
		if not plan:
			frappe.throw(_("No ClickPesa Yearly plan is enabled, so there is no price to expect."))
		self.plan, self.currency, self.amount_expected = plan.name, plan.currency, plan.amount
