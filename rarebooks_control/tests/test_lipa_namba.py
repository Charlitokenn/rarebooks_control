"""Spec 0034: Lipa Namba payments, reported by a customer site and confirmed or rejected by a Billing Manager."""

from threading import Barrier, Thread
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from rarebooks_control import api
from rarebooks_control.tests.control import answer, call, issued, make_plan, reset_billing
from rarebooks_control.tests.data_model import (
	BILLING_MANAGER,
	SYSTEM_MANAGER,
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

	def test_a_system_manager_reads_but_cannot_create(self):
		# covers: AC-13 (the user's choice: System Manager reads billing records only)
		frappe.set_user(SYSTEM_MANAGER)
		self.assertTrue(frappe.has_permission(LIPA_NAMBA, "read"))
		self.assertFalse(frappe.has_permission(LIPA_NAMBA, "create"))
		self.assertFalse(frappe.has_permission(LIPA_NAMBA, "write"))
		self.assertFalse(frappe.has_permission(LIPA_NAMBA, "delete"))

	def test_no_role_deletes_one(self):
		frappe.set_user(BILLING_MANAGER)
		self.assertTrue(frappe.has_permission(LIPA_NAMBA, "create"))
		self.assertFalse(frappe.has_permission(LIPA_NAMBA, "delete"))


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
