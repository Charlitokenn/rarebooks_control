"""Spec 0034: Lipa Namba payments, reported by a customer site and confirmed or rejected by a Billing Manager."""

from datetime import timedelta
from threading import Barrier, Thread
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, get_datetime, getdate

from rarebooks_control import api, billing
from rarebooks_control.signing import utc_now
from rarebooks_control.state import clickpesa_paid_until
from rarebooks_control.tests.control import answer, call, issued, make_plan, reset_billing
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
		self.plan = make_plan(amount=120000)
		self.ops = patch("rarebooks_control.api.send_ops").start()
		self.addCleanup(patch.stopall)
		self.row = make_site("duka.rarebooks.app")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		super().tearDown()


class IntegrationTestReportEndpoint(LipaNambaTestCase):
	def test_a_valid_report_is_kept_and_emailed_once(self):
		# covers: AC-7, AC-16 (no billing change)
		status, body = report(self.row, " qab12cd34e ")
		self.assertEqual((status, body), (200, {"reference": "QAB12CD34E", "status": "Reported"}))
		record = frappe.get_doc(LIPA_NAMBA, records()[0].name)
		self.assertEqual((record.status, record.source, record.site), ("Reported", "Page", self.row.name))
		self.assertEqual((record.plan, int(record.amount_expected)), (self.plan.name, 120000))
		self.assertEqual(self.ops.call_count, 1)
		self.assertIn("QAB12CD34E", " ".join(self.ops.call_args.args[1]))
		row = frappe.get_doc(SITE, self.row.name)
		self.assertFalse(row.paid_until)
		self.assertFalse(row.provider)

	def test_a_bad_id_answers_400(self):
		# covers: AC-7 (checked again on the control site)
		for value in ("abc", "QAB12CD34E1X2", "QAB-12CD34", 12345678):
			with self.subTest(value=value):
				status, _ = report(self.row, value)
				self.assertEqual(status, 400)
		self.assertEqual(records(), [])

	def test_the_same_id_twice_for_one_site_gives_one_record_and_one_email(self):
		# covers: AC-7 (same site and Reported)
		report(self.row)
		status, body = report(self.row)
		self.assertEqual((status, body["status"]), (200, "Reported"))
		self.assertEqual(len(records()), 1)
		self.assertEqual(self.ops.call_count, 1)

	def test_the_same_id_from_another_site_is_refused_without_naming_it(self):
		# covers: AC-7 (any other site)
		report(self.row)
		other = make_site("other.rarebooks.app")
		status, body = report(other)
		self.assertEqual((status, body), (409, {"refusal": "reference_used"}))
		self.assertNotIn(self.row.name, frappe.as_json(body))

	def test_a_confirmed_id_is_refused(self):
		# covers: AC-7 (same site and Confirmed)
		report(self.row)
		frappe.db.set_value(LIPA_NAMBA, records()[0].name, "status", "Confirmed")
		self.assertEqual(report(self.row), (409, {"refusal": "reference_used"}))

	def test_a_rejected_id_reported_again_opens_it_again(self):
		# covers: AC-7 (same site and Rejected)
		report(self.row)
		name = records()[0].name
		frappe.db.set_value(LIPA_NAMBA, name, {"status": "Rejected", "reported_on": "2026-01-01 00:00:00"})
		self.assertEqual(report(self.row)[0], 200)
		record = frappe.get_doc(LIPA_NAMBA, name)
		self.assertEqual(record.status, "Reported")
		self.assertGreater(str(record.reported_on), "2026-01-02")
		self.assertEqual(self.ops.call_count, 2)

	def test_a_fourth_open_report_is_refused(self):
		# covers: AC-7 (3 open records)
		for reference in ("AAAA11111", "BBBB22222", "CCCC33333"):
			self.assertEqual(report(self.row, reference)[0], 200)
		self.assertEqual(report(self.row, "DDDD44444"), (409, {"refusal": "too_many_reports"}))
		self.assertEqual(len(records()), 3)

	def test_refusals_before_any_record(self):
		with patch("rarebooks_control.api.removal.is_being_removed", return_value=True):
			self.assertEqual(report(self.row), (409, {"refusal": "being_removed"}))
		frappe.db.set_value("Books Plan", self.plan.name, "enabled", 0)
		self.assertEqual(report(self.row), (409, {"refusal": "plan_not_offered"}))
		pending = make_site("pending.rarebooks.app", config_status="Pending")
		self.assertEqual(report(pending), (409, {"refusal": "config_pending"}))
		self.assertEqual(records(), [])

	def test_a_live_paypal_subscription_is_refused(self):
		frappe.db.set_value(SITE, self.row.name, {"provider": "PayPal", "provider_reference": "I-LIVE"})
		with patch("rarebooks_control.api.paypal.get_subscription", return_value={"status": "ACTIVE"}):
			self.assertEqual(report(self.row), (409, {"refusal": "already_subscribed"}))

	def test_an_unsigned_report_is_refused(self):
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
		self.assertEqual(int(record.amount_expected), 120000)
		self.assertEqual(self.ops.call_count, 0)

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
	"""A naive UTC moment as the Dar es Salaam wall time a Billing Manager types (UTC+3)."""
	return str(moment + timedelta(hours=3)).split(".")[0]


class ConfirmTestCase(LipaNambaTestCase):
	def setUp(self):
		super().setUp()
		make_role_users()
		make_outgoing_email_account()
		frappe.db.set_value(SITE, self.row.name, {"time_zone": "Africa/Dar_es_Salaam", "language": "sw"})
		self.queue_push = patch("rarebooks_control.push.queue_push").start()
		report(self.row)
		self.name = records()[0].name
		frappe.set_user(BILLING_MANAGER)

	def confirm(self, amount="120,000", paid_on=None):
		paid_on = paid_on or statement(utc_now() - timedelta(hours=1))
		return billing.confirm_lipa_namba(self.name, amount, paid_on)


class IntegrationTestConfirm(ConfirmTestCase):
	def test_a_confirm_buys_a_year_like_clickpesa_and_pushes_it(self):
		# covers: AC-10, AC-16 (only the confirm writes paid_until)
		paid = utc_now() - timedelta(hours=1)
		result = self.confirm(paid_on=statement(paid))
		row = frappe.get_doc(SITE, self.row.name)
		expected = clickpesa_paid_until(None, paid.replace(microsecond=0), row.trial_ends_on, row.time_zone)
		self.assertEqual(result, {"status": "Confirmed", "paid_until": str(expected)})
		self.assertEqual(
			(row.provider, row.provider_reference, row.billing_period, row.auto_renews),
			("Lipa Namba", "QAB12CD34E", "Yearly", 0),
		)
		self.assertEqual(get_datetime(row.last_payment_on), paid.replace(microsecond=0))
		record = frappe.get_doc(LIPA_NAMBA, self.name)
		self.assertEqual(
			(record.status, record.confirmed_by, int(record.amount_received)),
			("Confirmed", BILLING_MANAGER, 120000),
		)
		event = frappe.get_doc("Books Payment Event", record.payment_event)
		self.assertEqual(
			(event.event_id, event.event_type, event.outcome, event.provider),
			(f"lipa:{self.name}", "lipa_namba_confirmed", "Applied", "Lipa Namba"),
		)
		self.queue_push.assert_called_with(self.row.name)
		self.assertTrue(
			frappe.db.exists("Email Queue", {"reference_doctype": SITE, "reference_name": self.row.name})
		)

	def test_a_wrong_amount_is_refused_with_both_amounts(self):
		# covers: AC-11
		with self.assertRaisesRegex(frappe.ValidationError, "119999 TZS.*120000 TZS"):
			self.confirm("119,999")
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value(LIPA_NAMBA, self.name, "status"), "Reported")
		self.assertFalse(frappe.db.get_value(SITE, self.row.name, "paid_until"))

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
		self.assertEqual(self.confirm()["paid_until"], str(getdate(add_days(later, 365))))

	def test_the_preview_shows_paid_until_and_the_ahead_warning(self):
		# covers: AC-10 (the confirm dialog's preview and warning)
		paid_on = statement(utc_now())
		preview = billing.preview_lipa_namba(self.name, paid_on)
		self.assertFalse(preview["already_ahead"])
		frappe.db.set_value(SITE, self.row.name, "paid_until", add_days(getdate(), 40))
		preview = billing.preview_lipa_namba(self.name, paid_on)
		self.assertTrue(preview["already_ahead"])
		self.assertEqual(preview["paid_until"], str(getdate(add_days(getdate(), 40 + 365))))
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
		record = frappe.get_doc(
			{"doctype": LIPA_NAMBA, "site": self.row.name, "transaction_id": "DESK1234"}
		).insert()
		self.name = record.name
		self.assertRaisesRegex(frappe.ValidationError, "is not the expected", self.confirm, "100")
		self.assertEqual(self.confirm()["status"], "Confirmed")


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
	def test_two_confirms_at_once_apply_one_year(self):
		# covers: AC-15
		frappe.set_user("Administrator")
		frappe.db.commit()
		self.addCleanup(commit_cleanup)
		paid_on = statement(utc_now() - timedelta(hours=1))

		def confirm():
			frappe.set_user(BILLING_MANAGER)
			return billing.confirm_lipa_namba(self.name, "120000", paid_on)["status"]

		results = run_together(confirm)
		self.assertEqual(results.count("Confirmed"), 1, results)
		self.assertIn("already", " ".join(str(result) for result in results))
		self.assertEqual(frappe.db.count("Books Payment Event", {"event_id": f"lipa:{self.name}"}), 1)


class IntegrationTestParallelReports(LipaNambaTestCase):
	def test_two_first_reports_at_once_give_one_record(self):
		# covers: AC-15 (the site row is locked first; a duplicate entry maps to the matrix, never a 500)
		frappe.db.commit()
		self.addCleanup(commit_cleanup)
		statuses = run_together(
			lambda: call(api.report_lipa_namba, report_body(self.row.name), self.secret()).status_code
		)
		self.assertEqual(statuses, [200, 200])
		self.assertEqual(len(records()), 1)
		self.assertEqual(self.ops.call_count, 1)

	def secret(self):
		return self.row.get_password("control_secret")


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
