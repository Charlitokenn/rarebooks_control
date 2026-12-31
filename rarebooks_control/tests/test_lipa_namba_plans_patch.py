"""The spec 0053 patch: ClickPesa rows become Lipa Namba ones or go, and a second run changes nothing (AC-1, AC-18)."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from rarebooks_control.patches.v0_1 import lipa_namba_plans
from rarebooks_control.tests.control import make_monthly_plan, make_plan, reset_billing
from rarebooks_control.tests.data_model import make_site

OLD = "ClickPesa"
PLAN, SITE = "Books Plan", "Books Hosted Site"
CHECKOUT, EVENT, PAYMENT = "Books Checkout", "Books Payment Event", "Books Lipa Namba Payment"


class IntegrationTestLipaNambaPlansPatch(IntegrationTestCase):
	def setUp(self):
		reset_billing()
		frappe.db.delete(PLAN)
		frappe.db.delete("Error Log", {"method": lipa_namba_plans.KEPT})
		patcher = patch("rarebooks_control.push.queue_push")
		self.queue_push = patcher.start()
		self.addCleanup(patcher.stop)

	def old_plan(self, **values):
		"""A ClickPesa plan as the last release left it."""
		plan = make_plan(**{"amount": 300000, "label": "Yearly", **values})
		frappe.db.set_value(PLAN, plan.name, "provider", OLD)
		return plan.name

	def old_payment(self, plan: str, site: str, amount=300000) -> str:
		"""A payment from before this release: no unit price, on the ClickPesa plan."""
		record = frappe.get_doc(
			{"doctype": PAYMENT, "site": site, "transaction_id": frappe.generate_hash(length=10).upper()}
		)
		record.flags.ignore_validate = True
		record.flags.ignore_mandatory = True
		record.update({"plan": plan, "currency": "TZS", "amount_expected": amount, "status": "Confirmed"})
		record.insert(ignore_permissions=True)
		return record.name

	def old_event(self, outcome: str) -> str:
		event = frappe.get_doc(
			{
				"doctype": EVENT,
				"event_id": f"old:{frappe.generate_hash()}",
				"provider": "PayPal",
				"event_type": "PAYMENT RECEIVED",
				"received_on": "2026-12-01 10:00:00",
				"outcome": outcome,
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value(EVENT, event.name, "provider", OLD)
		return event.name

	def old_checkout(self, plan: str, site: str) -> str:
		checkout = frappe.get_doc(
			{
				"doctype": CHECKOUT,
				"site": site,
				"plan": plan,
				"provider": "PayPal",
				"billing_period": "Yearly",
				"amount": 300000,
				"currency": "TZS",
				"provider_url": "https://pay.example.com",
				"return_url": f"https://{site}/books",
				"token_hash": frappe.generate_hash(),
				"status": "Created",
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value(CHECKOUT, checkout.name, "provider", OLD)
		return checkout.name

	def plans(self) -> list[tuple]:
		rows = frappe.get_all(
			PLAN,
			fields=["provider", "billing_period", "amount", "label", "enabled", "test_only"],
			order_by="billing_period asc, test_only asc",
		)
		return [tuple(row.values()) for row in rows]

	def snapshot(self) -> list:
		return [
			frappe.get_all(doctype, fields=["*"], order_by="name asc") for doctype in (PLAN, PAYMENT, SITE)
		]

	def test_the_whole_move_and_a_second_run(self):
		for enabled in (1, 0):
			with self.subTest(enabled=enabled):
				self.setUp()
				plan = self.old_plan(enabled=enabled)
				self.old_plan(amount=1000, label="Check", test_only=1)
				active = make_site("active.rarebooks.app", billing_period="Yearly", paid_until="2027-12-08")
				gone = make_site("gone.rarebooks.app", status="Removed")
				for row in (active, gone):
					frappe.db.set_value(SITE, row.name, "provider", OLD)
				payment = self.old_payment(plan, active.name)
				checkout, event = self.old_checkout(plan, active.name), self.old_event("Ignored")

				lipa_namba_plans.execute()
				self.assertEqual(
					self.plans(),
					[
						("Lipa Namba", "Monthly", 40000, "RareBooks Monthly", 1, 0),
						("Lipa Namba", "Yearly", 400000, "RareBooks Yearly", 1, 0),
						("Lipa Namba", "Yearly", 1000, "RareBooks Yearly (test)", 1, 1),
					],
				)
				record = frappe.get_doc(PAYMENT, payment)
				self.assertEqual(
					(
						record.plan,
						record.billing_period,
						record.months,
						record.unit_price,
						record.amount_expected,
					),
					(plan, "Yearly", 12, 300000, 300000),
				)
				active.reload()
				self.assertEqual((active.provider, active.push_status), ("Lipa Namba", "Pending"))
				self.assertEqual(str(active.paid_until), "2027-12-08")
				self.assertEqual(
					frappe.db.get_value(SITE, gone.name, ["provider", "push_status"]),
					("Lipa Namba", "Synced"),
				)
				self.queue_push.assert_called_with(active.name)
				self.assertFalse(frappe.db.exists(CHECKOUT, checkout))
				self.assertFalse(frappe.db.exists(EVENT, event))

				# Between the runs: a monthly payment, a changed price and a plan turned off.
				new = frappe.get_doc(
					{"doctype": PAYMENT, "site": active.name, "transaction_id": "QAB12CD34E", "months": 3}
				).insert(ignore_permissions=True)
				frappe.db.set_value(PLAN, plan, "amount", 450000)
				frappe.db.set_value(PLAN, new.plan, "enabled", 0)
				before = self.snapshot()
				lipa_namba_plans.execute()
				self.assertEqual(self.snapshot(), before)

	def test_a_new_control_site_gets_both_plans(self):
		# covers: AC-1
		lipa_namba_plans.execute()
		self.assertEqual(
			[(row[1], row[2], row[4]) for row in self.plans()], [("Monthly", 40000, 1), ("Yearly", 400000, 1)]
		)

	def test_a_test_plan_does_not_count_as_a_plan_of_its_period(self):
		# covers: AC-18
		make_monthly_plan(test_only=1, amount=500)
		lipa_namba_plans.execute()
		self.assertEqual(len(self.plans()), 3)

	def test_an_applied_payment_keeps_every_old_row_and_says_so_once(self):
		# covers: AC-18
		plan = self.old_plan()
		row = make_site("paid.rarebooks.app")
		checkout, event = self.old_checkout(plan, row.name), self.old_event("Applied")
		lipa_namba_plans.execute()
		lipa_namba_plans.execute()
		self.assertTrue(frappe.db.exists(CHECKOUT, checkout))
		self.assertTrue(frappe.db.exists(EVENT, event))
		self.assertEqual(frappe.db.count("Error Log", {"method": lipa_namba_plans.KEPT}), 1)
