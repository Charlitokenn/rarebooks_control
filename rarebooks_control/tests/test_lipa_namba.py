"""Spec 0034, 0035 and 0053: Lipa Namba payments, recorded in desk for a period and months, and confirmed or rejected
by a Billing Manager.

Spec 0035 retired the customer report flow (AC-11); `Page` records from 0034 stay confirmable."""

from datetime import datetime, timedelta
from threading import Barrier, Thread
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, add_years, get_datetime, getdate

from rarebooks_control import api, billing, push, reconcile
from rarebooks_control.signing import utc_now
from rarebooks_control.state import paid_period_end
from rarebooks_control.tests.control import (
	CustomerStub,
	answer,
	call,
	issued,
	make_monthly_plan,
	make_plan,
	reset_billing,
)
from rarebooks_control.tests.data_model import (
	BILLING_MANAGER,
	REMOVAL_MANAGER,
	SYSTEM_MANAGER,
	make_outgoing_email_account,
	make_role_users,
	make_site,
)

LIPA_NAMBA = "Books Lipa Namba Payment"
SITE = "Books Hosted Site"


def report_body(site, transaction_id="QAB12CD34E", **values):
	return {
		"site": site,
		"issued_at": issued(),
		"transaction_id": transaction_id,
		"trial_ends_on": "2026-12-08",
		"time_zone": "Africa/Dar_es_Salaam",
		"language": "sw",
		"company_name": "Duka la Mama",
		**values,
	}


def report(row, transaction_id="QAB12CD34E"):
	secret = row.get_password("control_secret")
	response = call(api.report_lipa_namba, report_body(row.name, transaction_id), secret)
	return response.status_code, answer(response, secret)


def records(**filters):
	return frappe.get_all(LIPA_NAMBA, filters=filters, fields=["name", "site", "status", "source"])


class LipaNambaTestCase(IntegrationTestCase):
	def setUp(self):
		reset_billing()
		frappe.db.delete("Books Plan")
		self.yearly = make_plan()
		self.monthly = make_monthly_plan()
		self.ops = patch("rarebooks_control.alerts.send_ops").start()
		self.addCleanup(patch.stopall)
		self.row = make_site("duka.rarebooks.app")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		super().tearDown()


class IntegrationTestRetiredReportEndpoint(LipaNambaTestCase):
	def test_a_signed_report_answers_plan_not_offered_and_keeps_nothing(self):
		# covers: spec 0035 AC-11 (signed 409, no record, no email)
		# Compared with the queue before the call, so an email left by a manual check on this site
		# doesn't fail the test: what matters is that the report adds none.
		before = set(frappe.get_all("Email Queue", pluck="name"))
		self.assertEqual(report(self.row), (409, {"refusal": "plan_not_offered"}))
		self.assertEqual(records(), [])
		self.ops.assert_not_called()
		self.assertEqual(set(frappe.get_all("Email Queue", pluck="name")) - before, set())

	def test_a_report_is_refused_the_same_way_whatever_it_carries(self):
		# covers: spec 0035 AC-11 (any body)
		for value in ("abc", "QAB12CD34E", 12345678, None):
			with self.subTest(value=value):
				self.assertEqual(report(self.row, value), (409, {"refusal": "plan_not_offered"}))
		self.assertEqual(records(), [])

	def test_an_unsigned_report_is_still_refused_401(self):
		# covers: spec 0035 AC-11 (the signature is checked first)
		response = call(api.report_lipa_namba, report_body(self.row.name), "wrong-secret")
		self.assertEqual(response.status_code, 401)
		self.assertEqual(records(), [])


class IntegrationTestDeskRecord(LipaNambaTestCase):
	def setUp(self):
		super().setUp()
		make_role_users()

	def test_a_billing_manager_creates_one_in_desk_with_no_email(self):
		# covers: AC-13
		frappe.set_user(BILLING_MANAGER)
		record = frappe.get_doc(
			{
				"doctype": LIPA_NAMBA,
				"site": self.row.name,
				"transaction_id": "qzz98yy77x",
				"status": "Confirmed",
			}
		).insert()
		self.assertEqual(
			(record.transaction_id, record.status, record.source), ("QZZ98YY77X", "Reported", "Desk")
		)
		self.assertEqual((record.billing_period, record.months), ("Monthly", 1))
		self.assertEqual((record.plan, int(record.unit_price)), (self.monthly.name, 40000))
		self.assertEqual(int(record.amount_expected), 40000)
		self.ops.assert_not_called()

	def test_the_status_changes_only_through_billing(self):
		record = frappe.get_doc(
			{"doctype": LIPA_NAMBA, "site": self.row.name, "transaction_id": "QZZ98YY77X"}
		)
		record.insert(ignore_permissions=True)
		record.status = "Confirmed"
		self.assertRaisesRegex(
			frappe.ValidationError, "Confirm and Reject", record.save, ignore_permissions=True
		)

	def test_a_system_or_removal_manager_reads_but_cannot_create(self):
		# covers: AC-13 (System Manager and Removal Manager read billing records only, amendment 2026-12-08)
		make_role_users()
		record = frappe.get_doc(
			{"doctype": LIPA_NAMBA, "site": self.row.name, "transaction_id": "QZZ98YY77X"}
		).insert(ignore_permissions=True)
		for user in (SYSTEM_MANAGER, REMOVAL_MANAGER):
			with self.subTest(user=user):
				frappe.set_user(user)
				self.assertTrue(frappe.has_permission(LIPA_NAMBA, "read", record))
				self.assertEqual(frappe.get_list(LIPA_NAMBA, pluck="name"), [record.name])
				self.assertFalse(frappe.has_permission(LIPA_NAMBA, "create"))
				self.assertFalse(frappe.has_permission(LIPA_NAMBA, "write", record))
				self.assertFalse(frappe.has_permission(LIPA_NAMBA, "delete", record))

	def test_a_user_with_no_billing_role_cannot_read_one(self):
		# covers: AC-13 (any other user, a Books User for example, can't read it)
		frappe.get_doc({"doctype": LIPA_NAMBA, "site": self.row.name, "transaction_id": "QZZ98YY77X"}).insert(
			ignore_permissions=True
		)
		user = "no-billing-role@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{"doctype": "User", "email": user, "first_name": "Clerk", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
		frappe.set_user(user)
		self.assertFalse(frappe.has_permission(LIPA_NAMBA, "read"))
		self.assertRaises(frappe.PermissionError, frappe.get_list, LIPA_NAMBA)

	def test_no_role_deletes_one(self):
		frappe.set_user(BILLING_MANAGER)
		self.assertTrue(frappe.has_permission(LIPA_NAMBA, "create"))
		self.assertFalse(frappe.has_permission(LIPA_NAMBA, "delete"))


def statement(moment) -> str:
	"""A naive UTC moment as the Dar es Salaam wall time a Billing Manager types (UTC+3), to the minute."""
	return (moment + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M")


def page_record(site: str, transaction_id: str = "QAB12CD34E") -> str:
	"""A `Page` record as the 0034 report flow left it, a year after the spec 0053 patch, so these tests prove such
	records stay confirmable."""
	record = frappe.new_doc(LIPA_NAMBA)
	record.update(
		{"site": site, "transaction_id": transaction_id, "source": "Page", "billing_period": "Yearly"}
	)
	record.flags.lipa_namba_write = True
	record.insert(ignore_permissions=True)
	return record.name


class ConfirmTestCase(LipaNambaTestCase):
	def setUp(self):
		super().setUp()
		make_role_users()
		make_outgoing_email_account()
		frappe.db.set_value(SITE, self.row.name, {"time_zone": "Africa/Dar_es_Salaam", "language": "sw"})
		self.queue_push = patch("rarebooks_control.push.queue_push").start()
		self.name = page_record(self.row.name)
		frappe.set_user(BILLING_MANAGER)

	def confirm(self, amount="400,000", paid_on=None, reason=None):
		paid_on = paid_on or statement(utc_now() - timedelta(hours=1))
		return billing.confirm_lipa_namba(self.name, amount, paid_on, reason)

	def desk_record(self, transaction_id="DESK1234", **values):
		"""A record made in desk, which `confirm` then confirms."""
		record = frappe.get_doc(
			{"doctype": LIPA_NAMBA, "site": self.row.name, "transaction_id": transaction_id, **values}
		).insert()
		self.name = record.name
		return record


class IntegrationTestConfirm(ConfirmTestCase):
	def test_a_confirm_buys_a_year_and_pushes_it(self):
		# covers: AC-10, AC-16 (only the confirm writes paid_until)
		paid = (utc_now() - timedelta(hours=1)).replace(second=0, microsecond=0)
		result = self.confirm(paid_on=statement(paid))
		row = frappe.get_doc(SITE, self.row.name)
		expected = paid_period_end(None, paid, row.trial_ends_on, row.time_zone, 12)
		self.assertEqual(result, {"status": "Confirmed", "paid_until": str(expected)})
		self.assertEqual(
			(row.provider, row.provider_reference, row.billing_period, row.auto_renews),
			("Lipa Namba", "QAB12CD34E", "Yearly", 0),
		)
		self.assertEqual(get_datetime(row.last_payment_on), paid)
		record = frappe.get_doc(LIPA_NAMBA, self.name)
		self.assertEqual(
			(record.status, record.confirmed_by, int(record.amount_received)),
			("Confirmed", BILLING_MANAGER, 400000),
		)
		event = frappe.get_doc("Books Payment Event", record.payment_event)
		self.assertEqual(
			(event.event_id, event.event_type, event.outcome, event.provider),
			(f"lipa:{self.name}", "lipa_namba_confirmed", "Applied", "Lipa Namba"),
		)
		self.queue_push.assert_called_with(self.row.name)
		self.assertEqual((row.state_version, row.push_status), (1, "Pending"))
		self.assertTrue(
			frappe.db.exists("Email Queue", {"reference_doctype": SITE, "reference_name": self.row.name})
		)

		# The customer site gets the new state in one push.
		stub = CustomerStub(row.get_password("control_secret"))
		with patch("rarebooks_control.push.post", stub):
			push.push_site(row.name)
		row.reload()
		self.assertEqual((row.push_status, row.pushed_version), ("Synced", 1))
		self.assertEqual(
			(stub.pushes[0]["paid_until"], stub.pushes[0]["provider_reference"]),
			(str(expected), "QAB12CD34E"),
		)

	def test_three_months_at_the_sites_own_price(self):
		# covers: spec 0053 AC-3, AC-8, AC-10, AC-12
		frappe.db.set_value(SITE, self.row.name, {"monthly_price_tzs": 35000, "language": "en"})
		record = self.desk_record(billing_period="Monthly", months=3)
		self.assertEqual((int(record.unit_price), int(record.amount_expected)), (35000, 105000))
		paid = (utc_now() - timedelta(hours=1)).replace(second=0, microsecond=0)
		preview = billing.preview_lipa_namba(self.name, statement(paid))
		with patch("rarebooks_control.billing.frappe.sendmail") as sendmail:
			result = self.confirm("105,000", statement(paid))
		expected = paid_period_end(None, paid, None, "Africa/Dar_es_Salaam", 3)
		self.assertEqual((result["paid_until"], preview["paid_until"]), (str(expected), str(expected)))
		row = frappe.get_doc(SITE, self.row.name)
		self.assertEqual((row.provider, row.billing_period, row.auto_renews), ("Lipa Namba", "Monthly", 0))
		sendmail.assert_called_once()
		message = sendmail.call_args.kwargs["message"]
		self.assertIn("Billing period: Monthly<br>Months paid: 3<br>", message)

	def test_a_yearly_receipt_has_no_months_line(self):
		# covers: spec 0053 AC-12
		frappe.db.set_value(SITE, self.row.name, "language", "en")
		with patch("rarebooks_control.billing.frappe.sendmail") as sendmail:
			self.confirm()
		self.assertNotIn("Months paid", sendmail.call_args.kwargs["message"])

	def test_a_shop_with_no_time_zone_is_read_in_dar_es_salaam(self):
		# covers: spec 0053 AC-10 (22:30 UTC on day 7 is 01:30 on day 8 in Dar es Salaam, so it is late)
		self.freeze(datetime(2027, 3, 18, 6))
		frappe.db.set_value(SITE, self.row.name, {"time_zone": None, "paid_until": "2027-03-10"})
		self.desk_record()
		self.assertEqual(self.confirm("40000", "2027-03-18 01:30")["paid_until"], "2027-04-17")

	def test_a_slow_confirm_costs_no_days(self):
		# covers: spec 0053 AC-10 (paid on 17 March in grace, confirmed on 25 March)
		self.freeze(datetime(2027, 3, 25, 9))
		frappe.db.set_value(SITE, self.row.name, "paid_until", "2027-03-10")
		self.desk_record()
		self.assertEqual(self.confirm("40000", "2027-03-17 12:00")["paid_until"], "2027-04-10")

	def freeze(self, now):
		for target in (
			"rarebooks_control.billing.utc_now",
			"rarebooks_control.rarebooks_control.doctype.books_lipa_namba_payment.books_lipa_namba_payment.utc_now",
		):
			patcher = patch(target, return_value=now)
			patcher.start()
			self.addCleanup(patcher.stop)

	def test_a_wrong_amount_is_refused_with_both_amounts(self):
		# covers: AC-11, spec 0053 AC-9 (a blank reason is no reason)
		for reason in (None, "", "   "):
			with (
				self.subTest(reason=reason),
				self.assertRaisesRegex(frappe.ValidationError, "399999 TZS.*400000 TZS.*Write a reason"),
			):
				self.confirm("399,999", reason=reason)
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value(LIPA_NAMBA, self.name, "status"), "Reported")
		self.assertFalse(frappe.db.get_value(SITE, self.row.name, "paid_until"))
		self.assertFalse(frappe.db.exists("Books Payment Event", {"site": self.row.name}))

	def test_a_wrong_amount_with_a_reason_is_confirmed_and_the_reason_is_kept(self):
		# covers: spec 0053 AC-9 (still there after the events lose their raw data)
		self.assertEqual(self.confirm("300,000", reason=" Paid the old price ")["status"], "Confirmed")
		record = frappe.get_doc(LIPA_NAMBA, self.name)
		self.assertEqual(
			(int(record.amount_received), int(record.amount_expected), record.confirmed_by),
			(300000, 400000, BILLING_MANAGER),
		)
		self.assertEqual(record.difference_reason, "Paid the old price")
		payload = frappe.db.get_value("Books Payment Event", record.payment_event, "raw_payload")
		self.assertIn("Paid the old price", payload)

		old = utc_now() - timedelta(days=91)
		frappe.db.set_value("Books Payment Event", record.payment_event, "received_on", old)
		reconcile.purge_raw_payloads()
		self.assertFalse(frappe.db.get_value("Books Payment Event", record.payment_event, "raw_payload"))
		self.assertEqual(
			frappe.db.get_value(LIPA_NAMBA, self.name, "difference_reason"), "Paid the old price"
		)

	def test_a_reason_with_the_right_amount_is_not_stored(self):
		# covers: spec 0053 AC-9
		self.confirm(reason="Not needed")
		self.assertFalse(frappe.db.get_value(LIPA_NAMBA, self.name, "difference_reason"))

	def test_no_reason_makes_a_zero_or_part_shilling_amount_good(self):
		# covers: spec 0053 AC-9
		for amount in ("0", "-400000", "400000.5"):
			with self.subTest(amount=amount):
				self.assertRaises(frappe.ValidationError, self.confirm, amount, reason="Because")

	def test_a_plan_of_another_period_is_refused(self):
		# covers: spec 0053 Control site code (the plan's period must be the record's)
		frappe.db.set_value("Books Plan", self.yearly.name, "billing_period", "Monthly")
		self.assertRaisesRegex(frappe.ValidationError, "isn't Yearly", self.confirm)

	def test_amount_text_rules(self):
		# covers: AC-11 (commas and spaces ignored; text, a fraction, zero and negatives refused)
		self.assertEqual(billing.whole_tzs(" 120 000 "), 120000)
		self.assertEqual(billing.whole_tzs("120000.00"), 120000)
		for value in ("abc", "120000.5", "0", "-120000", "", "1e400", "NaN"):
			with self.subTest(value=value):
				self.assertRaises(frappe.ValidationError, billing.whole_tzs, value)

	def test_payment_time_checks(self):
		# covers: AC-10 (not in the future, not more than 30 days before the report)
		self.assertRaisesRegex(
			frappe.ValidationError, "future", self.confirm, paid_on=statement(utc_now() + timedelta(hours=2))
		)
		self.assertRaisesRegex(
			frappe.ValidationError, "30 days", self.confirm, paid_on=statement(utc_now() - timedelta(days=31))
		)

	def test_the_statement_time_must_be_written_yyyy_mm_dd_hh_mm(self):
		# covers: spec 0035 AC-13 (anything else is refused, the preview included)
		message = "Write the time as YYYY-MM-DD HH:mm"
		for value in (
			"2026-12-08T13:00",
			"2026-12-08 13:00:00",
			"08/12/2026 13:00",
			"2026-12-08",
			"",
			"2026-13-08 13:00",
		):
			with self.subTest(value=value):
				self.assertRaisesRegex(
					frappe.ValidationError, message, billing.confirm_lipa_namba, self.name, "400000", value
				)
				self.assertRaisesRegex(
					frappe.ValidationError, message, billing.preview_lipa_namba, self.name, value
				)
		self.assertEqual(frappe.db.get_value(LIPA_NAMBA, self.name, "status"), "Reported")

	def test_the_statement_time_is_read_in_the_shop_zone_whatever_the_user_zone(self):
		# covers: spec 0035 AC-13 (a Nairobi shop: 13:00 is 10:00 UTC, for a Billing Manager on Tokyo or on none)
		self.assertEqual(
			str(billing.statement_time("2026-12-08 13:00", "Africa/Nairobi")), "2026-12-08 10:00:00"
		)
		self.assertEqual(str(billing.statement_time(" 2026-12-08 13:00 ", None)), "2026-12-08 10:00:00")
		frappe.db.set_value(SITE, self.row.name, "time_zone", "Africa/Nairobi")
		paid_on = statement(utc_now() - timedelta(hours=2))
		expected = get_datetime(paid_on) - timedelta(hours=3)
		for zone in ("Asia/Tokyo", None):
			with self.subTest(zone=zone):
				frappe.db.set_value("User", BILLING_MANAGER, "time_zone", zone)
				frappe.local.user_time_zone = None
				self.assertEqual(billing.statement_time(paid_on, "Africa/Nairobi"), expected)
		self.assertEqual(self.confirm(paid_on=paid_on)["status"], "Confirmed")
		self.assertEqual(get_datetime(frappe.db.get_value(LIPA_NAMBA, self.name, "paid_on")), expected)

	def test_a_removed_site_or_live_paypal_is_refused(self):
		# covers: AC-10
		with patch("rarebooks_control.billing.is_removed", return_value=True):
			self.assertRaisesRegex(frappe.ValidationError, "removed", self.confirm)
		with patch("rarebooks_control.api._has_live_subscription", return_value=True):
			self.assertRaisesRegex(frappe.ValidationError, "live PayPal", self.confirm)

	def test_a_second_confirm_is_refused(self):
		self.confirm()
		self.assertRaisesRegex(frappe.ValidationError, "already", self.confirm)

	def test_paid_until_never_moves_earlier(self):
		later = add_days(getdate(), 900)
		frappe.db.set_value(SITE, self.row.name, "paid_until", later)
		# A year that has a 29 February in it is a day longer.
		self.assertEqual(self.confirm()["paid_until"], str(getdate(add_years(later, 1))))

	def test_the_preview_shows_paid_until_and_the_ahead_warning(self):
		# covers: AC-10 (the confirm dialog's preview and warning)
		paid_on = statement(utc_now())
		preview = billing.preview_lipa_namba(self.name, paid_on)
		self.assertFalse(preview["already_ahead"])
		frappe.db.set_value(SITE, self.row.name, "paid_until", add_days(getdate(), 40))
		preview = billing.preview_lipa_namba(self.name, paid_on)
		self.assertTrue(preview["already_ahead"])
		self.assertEqual(preview["paid_until"], str(getdate(add_years(add_days(getdate(), 40), 1))))
		self.assertFalse(frappe.db.get_value(LIPA_NAMBA, self.name, "paid_on"))

	def test_only_a_billing_manager_confirms_or_rejects(self):
		# covers: AC-13
		for user in (SYSTEM_MANAGER, REMOVAL_MANAGER):
			with self.subTest(user=user):
				frappe.set_user(user)
				self.assertRaises(frappe.PermissionError, self.confirm)
				self.assertRaises(
					frappe.PermissionError, billing.reject_lipa_namba, self.name, "No such payment"
				)
				self.assertRaises(
					frappe.PermissionError, billing.preview_lipa_namba, self.name, statement(utc_now())
				)

	def test_a_desk_record_confirms_through_the_same_checks(self):
		# covers: AC-13
		self.desk_record()
		self.assertRaisesRegex(frappe.ValidationError, "is not the expected", self.confirm, "100")
		self.assertEqual(self.confirm("40000")["status"], "Confirmed")


class IntegrationTestPeriodAndMonths(ConfirmTestCase):
	def terms(self, record):
		return (
			record.plan,
			record.billing_period,
			record.months,
			int(record.unit_price),
			int(record.amount_expected),
		)

	def test_changing_the_period_prices_it_again_all_together(self):
		# covers: spec 0053 AC-8
		record = self.desk_record(months=2)
		self.assertEqual(self.terms(record), (self.monthly.name, "Monthly", 2, 40000, 80000))
		record.billing_period = "Yearly"
		record.save()
		self.assertEqual(self.terms(record), (self.yearly.name, "Yearly", 12, 400000, 400000))
		record.billing_period = "Monthly"
		record.save()
		self.assertEqual(self.terms(record), (self.monthly.name, "Monthly", 1, 40000, 40000))
		record.months = 11
		record.save()
		self.assertEqual(self.terms(record), (self.monthly.name, "Monthly", 11, 40000, 440000))

	def test_only_a_change_of_period_or_months_prices_it_again(self):
		# covers: spec 0053 AC-8 (at today's price)
		record = self.desk_record()
		frappe.db.set_value("Books Plan", self.monthly.name, "amount", 45000)
		record.save()
		self.assertEqual(self.terms(record), (self.monthly.name, "Monthly", 1, 40000, 40000))
		record.months = 2
		record.save()
		self.assertEqual(self.terms(record), (self.monthly.name, "Monthly", 2, 45000, 90000))

	def test_monthly_takes_1_to_11_months(self):
		# covers: spec 0053 AC-8
		for months in (0, 12, 13):
			with self.subTest(months=months):
				self.assertRaises(frappe.ValidationError, self.desk_record, months=months)

	def test_a_confirmed_payment_keeps_its_period_and_months(self):
		# covers: spec 0053 AC-8 (1 confirmed month never becomes 11)
		self.desk_record()
		self.confirm("40000")
		for values in ({"months": 11}, {"billing_period": "Yearly"}):
			with self.subTest(**values):
				record = frappe.get_doc(LIPA_NAMBA, self.name)
				record.update(values)
				self.assertRaisesRegex(frappe.ValidationError, "confirmed payment can't", record.save)

	def test_a_rejected_payment_can_still_change(self):
		# covers: spec 0053 AC-8
		self.desk_record()
		billing.reject_lipa_namba(self.name, "Wrong period")
		record = frappe.get_doc(LIPA_NAMBA, self.name)
		record.billing_period = "Yearly"
		record.save()
		self.assertEqual(self.terms(record)[1:], ("Yearly", 12, 400000, 400000))

	def test_the_price_and_the_reason_are_never_typed(self):
		# covers: spec 0053 Data model (GUARDED_FIELDS)
		self.desk_record()
		for values in ({"unit_price": 1}, {"amount_expected": 1}, {"difference_reason": "x"}):
			with self.subTest(**values):
				record = frappe.get_doc(LIPA_NAMBA, self.name)
				record.update(values)
				self.assertRaisesRegex(frappe.ValidationError, "Confirm and Reject", record.save)

	def test_no_plan_for_the_period_refuses_the_record(self):
		# covers: spec 0053 Value sourcing
		frappe.db.set_value("Books Plan", self.monthly.name, "enabled", 0)
		self.assertRaisesRegex(frappe.ValidationError, "No Lipa Namba Monthly plan", self.desk_record)


class IntegrationTestReject(ConfirmTestCase):
	def test_a_reject_emails_the_owner_in_swahili_and_leaves_billing(self):
		# covers: AC-12
		self.assertEqual(billing.reject_lipa_namba(self.name, "Hatukuona malipo haya")["status"], "Rejected")
		record = frappe.get_doc(LIPA_NAMBA, self.name)
		self.assertEqual((record.status, record.reject_reason), ("Rejected", "Hatukuona malipo haya"))
		frappe.set_user("Administrator")
		emails = frappe.get_all(
			"Email Queue",
			filters={"reference_doctype": LIPA_NAMBA, "reference_name": self.name},
			pluck="name",
		)
		self.assertEqual(len(emails), 1)
		self.assertFalse(frappe.db.get_value(SITE, self.row.name, "paid_until"))
		self.queue_push.assert_not_called()

	def test_the_rejection_email_is_written_in_the_site_language(self):
		# covers: AC-12, AC-17 (Swahili for a `sw` site)
		with patch("rarebooks_control.billing.frappe.sendmail") as sendmail:
			billing.reject_lipa_namba(self.name, "Wrong number")
		kwargs = sendmail.call_args.kwargs
		self.assertEqual(kwargs["recipients"], ["owner@example.com"])
		self.assertIn("Lipa Namba hayakuweza", kwargs["subject"])
		self.assertIn("Sababu: Wrong number", kwargs["message"])
		self.assertIn("QAB12CD34E", kwargs["message"])

	def test_the_rejection_email_asks_for_the_message_on_whatsapp_or_chat(self):
		# covers: spec 0035 AC-12 (no more "send it again from the Subscription page")
		frappe.db.set_value(SITE, self.row.name, "language", "en")
		with patch("rarebooks_control.billing.frappe.sendmail") as sendmail:
			billing.reject_lipa_namba(self.name, "Wrong number")
		message = sendmail.call_args.kwargs["message"]
		self.assertIn("Send us your M-Pesa message again on WhatsApp or in the support chat.", message)
		self.assertNotIn("Subscription page", message)

	def test_a_reject_needs_a_reason_and_a_reported_record(self):
		self.assertRaisesRegex(frappe.ValidationError, "reason", billing.reject_lipa_namba, self.name, "  ")
		billing.reject_lipa_namba(self.name, "Wrong number")
		self.assertRaises(frappe.ValidationError, billing.reject_lipa_namba, self.name, "Again")

	def test_no_owner_email_sends_nothing(self):
		frappe.db.set_value(SITE, self.row.name, "owner_email", None)
		billing.reject_lipa_namba(self.name, "Wrong number")
		self.assertFalse(frappe.db.exists("Email Queue", {"reference_name": self.name}))

	def test_a_rejected_record_can_be_confirmed_later(self):
		# covers: AC-12
		billing.reject_lipa_namba(self.name, "Not on the statement yet")
		self.assertEqual(self.confirm()["status"], "Confirmed")
		self.assertRaisesRegex(frappe.ValidationError, "already", self.confirm)


class IntegrationTestParallelConfirms(ConfirmTestCase):
	def test_two_confirms_at_once_apply_one_period(self):
		# covers: AC-15, spec 0053 AC-12
		frappe.set_user("Administrator")
		frappe.db.commit()
		self.addCleanup(commit_cleanup)
		paid_on = statement(utc_now() - timedelta(hours=1))

		def confirm():
			frappe.set_user(BILLING_MANAGER)
			return billing.confirm_lipa_namba(self.name, "400000", paid_on)["status"]

		results = run_together(confirm)
		self.assertEqual(results.count("Confirmed"), 1, results)
		# The one that waited sees the payment is done, or MariaDB refuses its read of the changed row (error 1020,
		# with `innodb_snapshot_isolation`). Either way it applied nothing.
		[refused] = [str(result) for result in results if result != "Confirmed"]
		self.assertTrue("already" in refused or "1020" in refused, refused)
		self.assertEqual(frappe.db.count("Books Payment Event", {"event_id": f"lipa:{self.name}"}), 1)
		paid_until = frappe.db.get_value(SITE, self.row.name, "paid_until")
		# The period starts on the shop's own day, which from midnight to 03:00 there is not yet the UTC one.
		zone = "Africa/Dar_es_Salaam"
		self.assertEqual(
			getdate(paid_until), paid_period_end(None, billing.statement_time(paid_on, zone), None, zone, 12)
		)


def commit_cleanup():
	reset_billing()
	frappe.db.delete("Books Plan")
	frappe.db.commit()


def run_together(work, count: int = 2) -> list:
	"""Run `work` in `count` threads, each with its own connection, released together by a barrier.

	Each thread commits its own work, as a request would. Returns each result, or the error's repr.
	"""
	site, sites_path = frappe.local.site, frappe.local.sites_path
	barrier, results = Barrier(count), [None] * count

	def run(index):
		frappe.init(site, sites_path=sites_path)
		frappe.connect()
		try:
			barrier.wait()
			results[index] = work()
			frappe.db.commit()
		except Exception as error:
			frappe.db.rollback()
			results[index] = repr(error)
		finally:
			frappe.destroy()

	threads = [Thread(target=run, args=(index,)) for index in range(count)]
	for thread in threads:
		thread.start()
	for thread in threads:
		thread.join()
	return results
