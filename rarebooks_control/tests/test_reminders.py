"""Spec 0053 AC-14: the emails before and after a Lipa Namba payment runs out."""

from datetime import datetime, timedelta
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.translate import clear_cache as clear_translations
from frappe.utils import getdate

from rarebooks_control import reminders
from rarebooks_control.tests.control import make_monthly_plan, make_plan, reset_billing
from rarebooks_control.tests.data_model import make_site

SITE = "Books Hosted Site"
SETTINGS = "Books Lipa Namba Settings"
OWNER = "owner@example.com"
PAID_UNTIL = "2027-03-10"


def at(day: str, hour: int = 9) -> datetime:
	"""An hour on a day in Dar es Salaam (UTC+3), as naive UTC."""
	return datetime.fromisoformat(day) + timedelta(hours=hour - 3)


class IntegrationTestReminders(IntegrationTestCase):
	def setUp(self):
		reset_billing()
		frappe.db.delete("Books Plan")
		self.monthly, self.yearly = make_monthly_plan(), make_plan()
		self.turn(1)
		clear_translations()
		patcher = patch("rarebooks_control.reminders.frappe.sendmail")
		self.sendmail = patcher.start()
		self.addCleanup(patcher.stop)
		self.addCleanup(self.turn, 0)

	def turn(self, on: int):
		frappe.db.set_single_value(SETTINGS, "send_reminders", on)
		frappe.db.commit()

	def site(self, name="duka.rarebooks.app", **values):
		values = {
			"provider": "Lipa Namba",
			"billing_period": "Monthly",
			"paid_until": PAID_UNTIL,
			"time_zone": "Africa/Dar_es_Salaam",
			"language": "en",
			"company_name": "Duka la Mama",
			**values,
		}
		return make_site(name, **values)

	def run_at(self, day: str, hour: int = 9) -> list[dict]:
		"""One hourly run. Returns the emails it queued."""
		self.sendmail.reset_mock()
		frappe.db.commit()
		with patch("rarebooks_control.reminders.utc_now", return_value=at(day, hour)):
			reminders.hourly()
		return [call.kwargs for call in self.sendmail.call_args_list]

	def test_the_notice_email(self):
		# covers: AC-14 (from 08:00 shop time, once, with both prices at the site's own price and the link)
		row = self.site(monthly_price_tzs=35000)
		self.assertEqual(self.run_at("2027-03-02"), [], "8 days left is still paid")
		self.assertEqual(self.run_at("2027-03-03", 7), [], "before 08:00")
		[email] = self.run_at("2027-03-03", 8)
		self.assertEqual(email["recipients"], [OWNER])
		self.assertEqual(email["subject"], "Your RareBooks payment runs out on 10 March 2027")
		self.assertEqual(
			email["message"].split("<br>"),
			[
				"The payment for Duka la Mama runs out on 10 March 2027. Nothing renews on its own, so pay again to keep working.",
				"Pay by M-Pesa Lipa Namba:",
				"Monthly: TZS 35,000",
				"Yearly: TZS 400,000",
				"See the number and how to pay: https://duka.rarebooks.app/books/subscription",
				"Already paid? Send us your M-Pesa message and we will confirm it.",
			],
		)
		self.assertEqual(self.run_at("2027-03-03", 9), [], "once per paid until")
		self.assertEqual(self.run_at("2027-03-10"), [])
		self.assertEqual(getdate(frappe.db.get_value(SITE, row.name, "renew_email_for")), getdate(PAID_UNTIL))

	def test_the_ended_email(self):
		# covers: AC-14 (the day after, with the last day of grace)
		self.site()
		self.run_at("2027-03-10")
		self.assertEqual(self.run_at("2027-03-11", 7), [])
		[email] = self.run_at("2027-03-11", 8)
		self.assertEqual(email["subject"], "Your RareBooks payment has run out")
		self.assertIn(
			"The payment for Duka la Mama ran out on 10 March 2027. You can keep working until 17 March 2027. After that your books are read only until you pay.",
			email["message"],
		)
		self.assertEqual(self.run_at("2027-03-12"), [])

	def test_a_missed_day_is_made_up_only_in_the_same_phase(self):
		# covers: AC-14
		self.site("late.rarebooks.app")
		[email] = self.run_at("2027-03-17")
		self.assertIn("has run out", email["subject"])
		self.site("gone.rarebooks.app")
		self.assertEqual(self.run_at("2027-03-18"), [], "read only already")

	def test_a_yearly_site_hears_14_days_before(self):
		# covers: AC-13, AC-14
		self.site(billing_period="Yearly")
		self.assertEqual(self.run_at("2027-02-23"), [])
		self.assertEqual(len(self.run_at("2027-02-24")), 1)

	def test_a_new_paid_until_allows_both_again(self):
		# covers: AC-14
		row = self.site()
		self.run_at("2027-03-05")
		self.run_at("2027-03-12")
		frappe.db.set_value(SITE, row.name, "paid_until", "2027-04-10")
		self.assertEqual(len(self.run_at("2027-04-05")), 1)
		self.assertEqual(len(self.run_at("2027-04-12")), 1)

	def test_who_gets_none(self):
		# covers: AC-14
		self.site("exempt.rarebooks.app", exempt=1)
		self.site("removed.rarebooks.app", status="Removed")
		self.site("paypal.rarebooks.app", provider="PayPal")
		self.site("unpaid.rarebooks.app", paid_until=None)
		self.assertEqual(self.run_at("2027-03-11"), [])

	def test_a_waiting_payment_stops_it_until_it_is_settled(self):
		# covers: AC-14
		row = self.site()
		payment = frappe.get_doc(
			{"doctype": "Books Lipa Namba Payment", "site": row.name, "transaction_id": "QAB12CD34E"}
		).insert(ignore_permissions=True)
		self.assertEqual(self.run_at("2027-03-11"), [])
		frappe.db.set_value(payment.doctype, payment.name, "status", "Rejected")
		self.assertEqual(len(self.run_at("2027-03-11", 10)), 1)

	def test_the_switch(self):
		# covers: AC-14 (off sends nothing and marks nothing)
		row = self.site()
		self.turn(0)
		self.assertEqual(self.run_at("2027-03-11"), [])
		self.assertIsNone(frappe.db.get_value(SITE, row.name, "ended_email_for"))

	def test_only_the_plans_on_offer_are_listed(self):
		# covers: AC-14, Reminder emails (with none, the "Pay by" line goes too)
		self.site()
		frappe.db.set_value("Books Plan", self.monthly.name, "enabled", 0)
		[email] = self.run_at("2027-03-05")
		self.assertNotIn("Monthly:", email["message"])
		self.assertIn("Yearly: TZS 400,000", email["message"])
		frappe.db.set_value("Books Plan", self.yearly.name, "enabled", 0)
		[email] = self.run_at("2027-03-11")
		self.assertNotIn("Pay by", email["message"])
		self.assertNotIn("Yearly:", email["message"])

	def test_one_broken_site_does_not_stop_the_rest_and_is_tried_again(self):
		# covers: AC-14
		broken, fine = self.site("a.rarebooks.app"), self.site("b.rarebooks.app")
		real = reminders.send

		def send(row, marker):
			if row.name == broken.name:
				raise RuntimeError("no mail account")
			real(row, marker)

		with (
			patch("rarebooks_control.reminders.send", send),
			patch("rarebooks_control.reminders.frappe.log_error") as log_error,
		):
			self.assertEqual(len(self.run_at("2027-03-11")), 1)
		log_error.assert_called_once()
		self.assertIsNone(frappe.db.get_value(SITE, broken.name, "ended_email_for"))
		self.assertIsNotNone(frappe.db.get_value(SITE, fine.name, "ended_email_for"))
		self.assertEqual(len(self.run_at("2027-03-11", 10)), 1)

	def test_a_shop_with_no_time_zone_keeps_dar_es_salaam_time(self):
		# covers: AC-14 (value sourcing)
		self.site(time_zone=None)
		self.assertEqual(self.run_at("2027-03-11", 7), [])
		self.assertEqual(len(self.run_at("2027-03-11", 8)), 1)

	def test_swahili(self):
		# covers: AC-14, AC-21
		self.site(language="sw")
		[email] = self.run_at("2027-03-05")
		self.assertIn("10 Machi 2027", email["subject"])
		for text in ("Lipa kwa M-Pesa Lipa Namba:", "Kwa mwezi: TZS 40,000", "Kwa mwaka: TZS 400,000"):
			self.assertIn(text, email["message"])
		self.assertNotIn("Already paid?", email["message"])
