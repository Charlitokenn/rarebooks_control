"""Lipa Namba becomes the way to pay in Tanzania, monthly or yearly, and ClickPesa goes (spec 0053 AC-1, AC-18).

Rows are changed in place, so old Lipa Namba payments keep their plan link. A second run changes no payment, plan
or price, and adds no plan: it finds no ClickPesa row, no payment without a unit price, and both plans there.
Undoing it needs the database backup taken before the update.
"""

import frappe

OLD, NEW = "ClickPesa", "Lipa Namba"
PLAN, SITE = "Books Plan", "Books Hosted Site"
CHECKOUT, EVENT, PAYMENT = "Books Checkout", "Books Payment Event", "Books Lipa Namba Payment"
SETTINGS = "Books Lipa Namba Settings"
PLANS = {"Monthly": (40000, "RareBooks Monthly"), "Yearly": (400000, "RareBooks Yearly")}
TEST_LABEL = "RareBooks Yearly (test)"
KEPT = "ClickPesa payments were kept, since one was applied"


def execute():
	move_plans()
	add_missing_plans()
	price_old_payments()
	move_sites()
	remove_old_payments()
	frappe.db.delete("Singles", {"doctype": SETTINGS, "field": "image_amount"})


def move_plans():
	for name in frappe.get_all(PLAN, filters={"provider": OLD}, pluck="name"):
		plan = frappe.get_doc(PLAN, name)
		plan.provider, plan.billing_period = NEW, "Yearly"
		if plan.test_only:
			plan.label = TEST_LABEL
		else:
			plan.amount, plan.label = PLANS["Yearly"]
			plan.enabled = 1
		plan.save(ignore_permissions=True)


def add_missing_plans():
	"""Only when no plan of that period exists, enabled or not, so a plan you turned off or repriced stays so."""
	for period, (amount, label) in PLANS.items():
		if frappe.db.exists(PLAN, {"provider": NEW, "billing_period": period, "test_only": 0}):
			continue
		frappe.get_doc(
			{
				"doctype": PLAN,
				"provider": NEW,
				"billing_period": period,
				"currency": "TZS",
				"amount": amount,
				"label": label,
				"enabled": 1,
			}
		).insert(ignore_permissions=True)


def price_old_payments():
	"""Every payment recorded before this release bought a year; every later one has a unit price."""
	for row in frappe.get_all(PAYMENT, filters={"unit_price": 0}, fields=["name", "amount_expected"]):
		frappe.db.set_value(
			PAYMENT,
			row.name,
			{"billing_period": "Yearly", "months": 12, "unit_price": row.amount_expected},
			update_modified=False,
		)


def move_sites():
	for row in frappe.get_all(SITE, filters={"provider": OLD}, fields=["name", "status"]):
		if row.status != "Active":
			frappe.db.set_value(SITE, row.name, "provider", NEW, update_modified=False)
			continue
		# A save, so the site hears its new provider in a push.
		site = frappe.get_doc(SITE, row.name)
		site.provider = NEW
		site.save(ignore_permissions=True)


def remove_old_payments():
	if frappe.db.exists(EVENT, {"provider": OLD, "outcome": "Applied"}):
		if not frappe.db.exists("Error Log", {"method": KEPT}):
			frappe.log_error(
				KEPT, "Their checkouts and payment events still name ClickPesa (spec 0053 AC-18)."
			)
		return
	frappe.db.delete(EVENT, {"provider": OLD})
	frappe.db.delete(CHECKOUT, {"provider": OLD})
