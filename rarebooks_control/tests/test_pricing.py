"""Spec 0053: what a site pays (AC-1 to AC-3) and what a paid period covers (AC-10, AC-11)."""

from datetime import date, datetime
from decimal import Decimal

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase

from rarebooks_control import api, state
from rarebooks_control.pricing import price_for, tzs_prices
from rarebooks_control.state import add_months, paid_period_end
from rarebooks_control.tests.control import (
	answer,
	call,
	make_monthly_plan,
	make_paypal_plan,
	make_plan,
	reset_billing,
)
from rarebooks_control.tests.data_model import BILLING_MANAGER, SYSTEM_MANAGER, make_role_users, make_site
from rarebooks_control.tests.test_api import site_body

SITE = "Books Hosted Site"
ZONE = "Africa/Dar_es_Salaam"


class IntegrationTestPrice(IntegrationTestCase):
	def setUp(self):
		reset_billing()
		frappe.db.delete("Books Plan")
		self.monthly, self.yearly = make_monthly_plan(), make_plan()

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_the_sites_own_price_else_the_plan(self):
		# covers: AC-2, AC-3
		for values, monthly, yearly in (
			({}, 40000, 400000),
			({"monthly_price_tzs": 35000}, 35000, 400000),
			({"yearly_price_tzs": 300000}, 40000, 300000),
			({"monthly_price_tzs": 0, "yearly_price_tzs": 0}, 40000, 400000),
		):
			with self.subTest(**values):
				row = frappe._dict(values)
				self.assertEqual(price_for(row, self.monthly), Decimal(monthly))
				self.assertEqual(price_for(row, self.yearly), Decimal(yearly))

	def test_a_new_default_moves_only_sites_with_no_price_of_their_own(self):
		# covers: AC-1, AC-2
		own = make_site("own.rarebooks.app", monthly_price_tzs=35000)
		default = make_site("default.rarebooks.app")
		self.monthly.amount = 50000
		self.monthly.save(ignore_permissions=True)
		self.assertEqual(tzs_prices(default), {"Monthly": Decimal(50000), "Yearly": Decimal(400000)})
		self.assertEqual(tzs_prices(own)["Monthly"], Decimal(35000))
		own.monthly_price_tzs = 0
		self.assertEqual(tzs_prices(own)["Monthly"], Decimal(50000))

	def test_a_test_plan_and_a_dollar_plan_ignore_the_own_price(self):
		# covers: AC-3
		row = make_site(
			"tester.rarebooks.app", allow_test_plans=1, monthly_price_tzs=35000, yearly_price_tzs=300000
		)
		make_monthly_plan(amount=1000, test_only=1)
		dollars = make_paypal_plan(amount=9.99)
		self.assertEqual(tzs_prices(row), {"Monthly": Decimal(1000), "Yearly": Decimal(300000)})
		self.assertEqual(price_for(row, dollars), Decimal("9.99"))

	def test_a_plan_turned_off_is_not_offered(self):
		# covers: AC-14 (value sourcing: only plans on offer)
		row = make_site("one.rarebooks.app", monthly_price_tzs=35000)
		frappe.db.set_value("Books Plan", self.monthly.name, "enabled", 0)
		self.assertEqual(list(tzs_prices(row)), ["Yearly"])

	def test_a_signed_get_state_carries_the_sites_own_price(self):
		# covers: AC-3, AC-4
		row = make_site("state.rarebooks.app", monthly_price_tzs=35000)
		secret = row.get_password("control_secret")
		plans = answer(call(api.get_state, site_body(row.name), secret), secret)["plans"]
		self.assertEqual(
			{plan["billing_period"]: plan["amount"] for plan in plans}, {"Monthly": 35000, "Yearly": 400000}
		)

	def test_only_a_billing_manager_sets_a_price_and_it_is_kept_in_the_history(self):
		# covers: AC-2
		make_role_users()
		row = make_site("price.rarebooks.app")
		frappe.set_user(SYSTEM_MANAGER)
		doc = frappe.get_doc(SITE, row.name)
		doc.monthly_price_tzs = 1
		self.assertRaises(frappe.PermissionError, doc.save)

		frappe.set_user(BILLING_MANAGER)
		doc = frappe.get_doc(SITE, row.name)
		doc.monthly_price_tzs = 35000
		doc.save(ignore_version=False)
		doc.yearly_price_tzs = -1
		self.assertRaises(frappe.ValidationError, doc.save)
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value(SITE, row.name, "monthly_price_tzs"), 35000)
		[version] = frappe.get_all("Version", {"ref_doctype": SITE, "docname": row.name}, pluck="data")
		self.assertIn("monthly_price_tzs", version)


class UnitTestPaidPeriod(UnitTestCase):
	def test_the_days_both_apps_share(self):
		# covers: spec 0053 Key invariants. `frappe_books/subscription/clock.py` holds the same days; a test there
		# pins them too.
		self.assertEqual(state.GRACE_DAYS, 7)
		self.assertEqual(state.RENEW_NOTICE_DAYS, {"Monthly": 7, "Yearly": 14})

	def test_month_ends(self):
		# covers: AC-11
		for start, months, end in (
			(date(2027, 1, 31), 1, date(2027, 2, 28)),
			(date(2027, 1, 30), 1, date(2027, 2, 28)),
			(date(2027, 1, 28), 1, date(2027, 2, 27)),
			(date(2027, 3, 1), 1, date(2027, 3, 31)),
			(date(2027, 3, 31), 1, date(2027, 4, 30)),
			(date(2028, 2, 29), 12, date(2029, 2, 28)),
		):
			with self.subTest(start=start, months=months):
				self.assertEqual(add_months(start, months), end)

	def test_paying_during_the_trial_starts_after_it(self):
		# covers: AC-10
		paid_on = datetime(2026, 11, 28, 9)
		self.assertEqual(paid_period_end(None, paid_on, date(2026, 12, 8), ZONE, 1), date(2027, 1, 8))
		self.assertEqual(paid_period_end(None, paid_on, date(2026, 12, 8), ZONE, 12), date(2027, 12, 8))

	def test_an_early_or_grace_payment_runs_on_from_the_old_end(self):
		# covers: AC-10 (paying in grace buys no free days)
		for day, end in ((1, date(2027, 4, 10)), (10, date(2027, 4, 10)), (17, date(2027, 4, 10))):
			with self.subTest(day=day):
				paid_on = datetime(2027, 3, day, 9)
				self.assertEqual(paid_period_end(date(2027, 3, 10), paid_on, None, ZONE, 1), end)

	def test_a_payment_after_grace_starts_on_the_day_it_was_paid(self):
		# covers: AC-10
		paid_on = datetime(2027, 3, 18, 9)
		self.assertEqual(paid_period_end(date(2027, 3, 10), paid_on, None, ZONE, 1), date(2027, 4, 17))

	def test_the_day_is_the_shops_own(self):
		# covers: AC-10 (22:30 UTC is 01:30 the next day in Dar es Salaam)
		paid_on = datetime(2027, 3, 1, 22, 30)
		self.assertEqual(paid_period_end(None, paid_on, None, ZONE, 1), date(2027, 4, 1))
		self.assertEqual(paid_period_end(None, paid_on, None, "Not/AZone", 1), date(2027, 3, 31))
