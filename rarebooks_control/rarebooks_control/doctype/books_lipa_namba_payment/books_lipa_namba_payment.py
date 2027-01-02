# Copyright (c) 2026, RareBooks and contributors
# For license information, please see license.txt

import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from rarebooks_control.signing import utc_now

SITE = "Books Hosted Site"
YEAR_MONTHS = 12
REFERENCE_PATTERN = re.compile(r"^[A-Z0-9]{8,12}$")
# Changed only by `billing`, which sets `flags.lipa_namba_write` (spec 0034 AC-10, AC-12), and by the price rule
# here when the period or the months change (spec 0053 AC-8).
GUARDED_FIELDS = (
	"status",
	"source",
	"plan",
	"currency",
	"unit_price",
	"amount_expected",
	"reported_on",
	"amount_received",
	"difference_reason",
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
		billing_period: DF.Literal["Monthly", "Yearly"]
		confirmed_by: DF.Link | None
		confirmed_on: DF.Datetime | None
		currency: DF.Data | None
		difference_reason: DF.SmallText | None
		months: DF.Int
		paid_on: DF.Datetime | None
		payment_event: DF.Link | None
		plan: DF.Link
		reject_reason: DF.SmallText | None
		reported_on: DF.Datetime
		site: DF.Link
		source: DF.Literal["Page", "Desk"]
		status: DF.Literal["Reported", "Confirmed", "Rejected"]
		transaction_id: DF.Data
		unit_price: DF.Currency
	# end: auto-generated types

	def validate(self):
		reference = normalize_reference(self.transaction_id)
		if not reference:
			frappe.throw(_("The transaction ID must be 8 to 12 letters and numbers."))
		self.transaction_id = reference
		if self.is_new():
			self.set_report_values()
			self.set_months()
			self.set_price()
			return
		if not self.flags.lipa_namba_write:
			changed = [field for field in GUARDED_FIELDS if self.has_value_changed(field)]
			if changed:
				frappe.throw(_("Use the Confirm and Reject buttons to change a Lipa Namba payment."))
		self.set_months()
		if self.has_value_changed("billing_period") or self.has_value_changed("months"):
			if self.get_doc_before_save().status == "Confirmed":
				frappe.throw(_("The billing period and months of a confirmed payment can't be changed."))
			# After the guarded check, so this update of the price doesn't trip it (spec 0053 AC-8).
			self.set_price()

	def before_save(self):
		"""A shop that says it paid isn't removed before the payment is checked (spec 0053 AC-16). Before the row is
		written, so the removal case is always locked first."""
		from rarebooks_control.billing import is_removed
		from rarebooks_control.removal import release_drop

		if self.status != "Reported":
			return
		release_drop(self.site)
		if is_removed(frappe.get_doc(SITE, self.site)):
			frappe.msgprint(
				_(
					"Site {0} is already removed or being removed, so settle this payment with the shop."
				).format(self.site),
				indicator="orange",
			)

	def set_report_values(self):
		"""A new record is `Reported` (spec 0034 AC-7). One made in desk is `Desk`; a `Page` one came from the
		report endpoint spec 0035 retired."""
		if not self.flags.lipa_namba_write:
			self.source = "Desk"
		self.status = "Reported"
		self.reported_on = utc_now()
		# 0 and not None: the database holds 0, so the next save from the same open form must see no change.
		self.amount_received = 0
		for field in (
			"paid_on",
			"payment_event",
			"confirmed_by",
			"confirmed_on",
			"difference_reason",
		):
			self.set(field, None)
		self.reject_reason = None

	def set_months(self):
		"""Yearly is always 12 months, Monthly 1 to 11 (spec 0053 AC-8). Going back to Monthly starts at 1."""
		self.months = cint(self.months)
		if self.billing_period == "Yearly":
			self.months = YEAR_MONTHS
			return
		if self.months == YEAR_MONTHS and not self.is_new() and self.has_value_changed("billing_period"):
			self.months = 1
		if not 1 <= self.months < YEAR_MONTHS:
			frappe.throw(_("A monthly payment is for 1 to 11 months. Choose Yearly for a year."))

	def set_price(self):
		"""The plan and the expected amount at the site's price today (spec 0053 AC-3, AC-8)."""
		from rarebooks_control.api import plan_for
		from rarebooks_control.pricing import LOCAL_PROVIDER, price_for

		row = frappe.get_doc(SITE, self.site)
		plan = plan_for(row, LOCAL_PROVIDER, self.billing_period)
		if not plan:
			frappe.throw(
				_("No Lipa Namba {0} plan is enabled, so there is no price to expect.").format(
					_(self.billing_period)
				)
			)
		self.plan, self.currency = plan.name, plan.currency
		self.unit_price = price_for(row, plan)
		self.amount_expected = self.unit_price * (self.months if self.billing_period == "Monthly" else 1)
