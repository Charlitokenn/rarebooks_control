"""PostHog lifecycle events from the control site (spec 0027 AC-12 to AC-17)."""

import json
import logging
import uuid
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests import IntegrationTestCase

import rarebooks_control
from rarebooks_control import analytics, billing, onboarding, removal
from rarebooks_control.providers import posthog
from rarebooks_control.tests.control import make_plan, reset_billing
from rarebooks_control.tests.data_model import make_site
from rarebooks_control.tests.test_onboarding import ASK, CLERK, OnboardingTestCase

KEY = "phc_control_test"
SIGNUP = "Books Signup"
SEND = "rarebooks_control.analytics.send_batch"
NOW = datetime(2026, 11, 28, 12, 0, 0, 123000)
MARKETING_ID = "019a0000-0000-7000-8000-000000000abc"
OWNER = "owner@example.com"


def posthog_key(value=KEY):
	return patch.dict(frappe.conf, {"posthog_project_key": value})


class AnalyticsTestCase(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		reset_billing()
		frappe.db.delete(SIGNUP)
		frappe.db.delete("Books Plan")
		self.jobs = []
		for target, value in (
			("frappe.enqueue", MagicMock(side_effect=lambda method, **kw: self.jobs.append((method, kw)))),
			("rarebooks_control.analytics.utc_now", MagicMock(return_value=NOW)),
			("rarebooks_control.billing.send_receipt", MagicMock()),
		):
			patcher = patch(target, value)
			patcher.start()
			self.addCleanup(patcher.stop)
		key = posthog_key()
		key.start()
		self.addCleanup(key.stop)

	def tearDown(self):
		frappe.db.rollback()
		reset_billing()
		frappe.db.delete(SIGNUP)
		frappe.db.commit()
		super().tearDown()

	def batches(self, event=None) -> list[list[dict]]:
		found = [kw["batch"] for method, kw in self.jobs if method == SEND]
		return [batch for batch in found if event is None or batch[0]["event"] == event]

	def only(self, event) -> list[dict]:
		batches = self.batches(event)
		self.assertEqual(len(batches), 1, f"{event}: {len(batches)} batches")
		return batches[0]

	def signup(self, **values):
		return frappe.get_doc(
			{
				"doctype": SIGNUP,
				"email": OWNER,
				"email_key": onboarding.email_key(OWNER),
				"clerk_user_id": "user_analytics",
				"first_name": "Asha",
				"company_name": "Asha Hardware",
				"subdomain": "asha",
				"time_zone": "Africa/Dar_es_Salaam",
				"status": "Preparing",
				"requested_on": NOW,
				**values,
			}
		).insert(ignore_permissions=True)

	def checkout(self, row, plan, **values):
		return frappe.get_doc(
			{
				"doctype": "Books Checkout",
				"site": row.name,
				"plan": plan.name,
				"provider": plan.provider,
				"billing_period": plan.billing_period,
				"amount": plan.amount,
				"currency": plan.currency,
				"return_url": "https://asha.rarebooks.cc/books",
				"status": "Created",
				"order_reference": "RB00000001",
				"token_hash": frappe.generate_hash(),
				**values,
			}
		).insert(ignore_permissions=True)


class TestBatch(AnalyticsTestCase):
	# covers: AC-12, AC-16
	def test_an_event_and_its_group_identify_as_plain_json(self):
		row = make_site(
			"asha.rarebooks.cc", trial_ends_on=date(2026, 12, 12), time_zone="Africa/Dar_es_Salaam"
		)
		event, group = analytics.build_batch("site_ready", row, None, {}, NOW, None)

		for item in (event, group):
			self.assertEqual(set(item), {"event", "uuid", "distinct_id", "timestamp", "properties"})
			for field in ("event", "uuid", "distinct_id", "timestamp"):
				self.assertIsInstance(item[field], str)
			self.assertIsInstance(item["properties"], dict)
		self.assertEqual(event["timestamp"], "2026-11-28T12:00:00.123Z")
		self.assertEqual(event["distinct_id"], "site:asha.rarebooks.cc")
		# spec 0037 AC-7: a site with no Books Signup says so with `acquisition_source: "none"`.
		self.assertEqual(
			event["properties"],
			{
				"$groups": {"site": "asha.rarebooks.cc"},
				"site_key": "asha.rarebooks.cc",
				"acquisition_source": "none",
			},
		)
		self.assertEqual(group["event"], "$groupidentify")
		self.assertEqual(group["properties"]["$group_type"], "site")
		self.assertEqual(group["properties"]["$group_key"], "asha.rarebooks.cc")
		self.assertEqual(
			set(group["properties"]["$group_set"]),
			{
				"phase",
				"provider",
				"billing_period",
				"auto_renews",
				"exempt",
				"trial_ends_on",
				"paid_until",
				"time_zone",
				"created_on",
			},
		)
		self.assertEqual(group["properties"]["$group_set"]["phase"], "trial")
		sent = json.dumps([event, group])
		self.assertNotIn(OWNER, sent)

	# covers: AC-13
	def test_the_same_moment_gives_the_same_uuid(self):
		row = make_site("asha.rarebooks.cc")
		first = analytics.build_batch("site_ready", row, None, {}, NOW, None)[0]["uuid"]
		again = analytics.build_batch("site_ready", row, None, {}, NOW, None)[0]["uuid"]
		later = analytics.build_batch("site_ready", row, None, {}, datetime(2026, 11, 29), None)[0]["uuid"]
		self.assertEqual(first, again)
		self.assertNotEqual(first, later)

	# covers: AC-16
	def test_the_phase_of_a_site(self):
		today = date(2026, 11, 28)
		site = frappe._dict(status="Active", exempt=0, paid_until=None, trial_ends_on=None, time_zone="UTC")
		cases = [
			({"status": "Removed", "exempt": 1}, "removed"),
			({"exempt": 1}, "exempt"),
			({"paid_until": today}, "paid"),
			({"trial_ends_on": today}, "trial"),
			({"paid_until": date(2026, 11, 27), "trial_ends_on": date(2026, 11, 1)}, "lapsed"),
		]
		for values, expected in cases:
			with self.subTest(expected=expected):
				self.assertEqual(analytics.phase(frappe._dict({**site, **values}), today), expected)

	# covers: AC-14
	def test_amounts_are_strings_in_the_currency_unit(self):
		self.assertEqual(analytics.amount_text(Decimal("120000.4"), "TZS"), "120000")
		self.assertEqual(analytics.amount_text(Decimal("9.995"), "USD"), "10.00")
		self.assertEqual(analytics.amount_text(Decimal("9.5"), "USD"), "9.50")

	# covers: AC-13, AC-19
	def test_no_key_queues_nothing(self):
		row = make_site("asha.rarebooks.cc")
		with posthog_key(None):
			analytics.queue_event("site_ready", site=row)
		self.assertEqual(self.batches(), [])

	# covers: AC-13
	def test_the_job_runs_after_commit_on_the_short_queue_once(self):
		row = make_site("asha.rarebooks.cc")
		analytics.queue_event("site_ready", site=row, moment=NOW)
		[(_method, kwargs)] = [job for job in self.jobs if job[0] == SEND]
		self.assertEqual(kwargs["queue"], "short")
		self.assertTrue(kwargs["enqueue_after_commit"])
		self.assertTrue(kwargs["deduplicate"])
		self.assertEqual(kwargs["job_id"], f"posthog:{kwargs['batch'][0]['uuid']}")

	# covers: AC-13
	def test_a_build_failure_never_reaches_the_caller(self):
		row = make_site("asha.rarebooks.cc")
		with patch("rarebooks_control.analytics.build_batch", side_effect=RuntimeError):
			analytics.queue_event("site_ready", site=row)
		self.assertEqual(self.batches(), [])


class TestAfterCommit(IntegrationTestCase):
	# covers: AC-13
	def test_a_rolled_back_transaction_sends_nothing(self):
		reset_billing()
		queue = MagicMock(count=0)
		with (
			posthog_key(),
			patch("frappe.utils.background_jobs.get_queue", return_value=queue),
			patch("frappe.utils.background_jobs._check_queue_size"),
			patch("frappe.utils.background_jobs.get_job", return_value=None),
		):
			row = make_site("rollback.rarebooks.cc")
			analytics.queue_event("site_ready", site=row)
			frappe.db.rollback()
			frappe.db.commit()
			queue.enqueue_call.assert_not_called()

			row = make_site("commit.rarebooks.cc")
			analytics.queue_event("site_ready", site=row)
			frappe.db.commit()
			queue.enqueue_call.assert_called_once()
		reset_billing()


class TestCallSites(AnalyticsTestCase):
	# covers: AC-14, AC-16
	def test_payment_confirmed_from_clickpesa_with_is_renewal(self):
		plan = make_plan()
		row = make_site(
			"asha.rarebooks.cc", trial_ends_on=date(2026, 12, 12), time_zone="Africa/Dar_es_Salaam"
		)
		payment = {
			"collectedAmount": "120000",
			"collectedCurrency": "TZS",
			"createdAt": "2026-11-28T09:00:00Z",
		}
		billing.apply_clickpesa(row, self.checkout(row, plan), payment)
		billing.apply_clickpesa(
			row,
			self.checkout(row, plan, order_reference="RB00000002"),
			{**payment, "createdAt": "2027-11-20T09:00:00Z"},
		)

		first, second = self.batches("payment_confirmed")
		self.assertEqual(
			{key: first[0]["properties"][key] for key in ("provider", "plan", "billing_period", "currency")},
			{"provider": "ClickPesa", "plan": plan.name, "billing_period": "Yearly", "currency": "TZS"},
		)
		self.assertEqual(first[0]["properties"]["amount"], "120000")
		self.assertIs(first[0]["properties"]["is_renewal"], False)
		self.assertIs(second[0]["properties"]["is_renewal"], True)
		# `$group_set` holds the new paid_until.
		self.assertEqual(first[1]["properties"]["$group_set"]["phase"], "paid")
		self.assertIsNotNone(first[1]["properties"]["$group_set"]["paid_until"])

	# covers: AC-14
	def test_payment_confirmed_and_auto_renew_ended_from_paypal(self):
		plan = make_plan(
			provider="PayPal",
			currency="USD",
			amount=10,
			billing_period="Monthly",
			label="Monthly",
			paypal_plan_id="P-TEST",
		)
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		checkout = self.checkout(row, plan, order_reference=None)
		subscription = {"id": "I-1", "status": "ACTIVE", "billing_info": {}}
		payment = {"time": datetime(2026, 11, 28, 9), "amount": Decimal("9.995"), "currency": "USD"}
		billing.apply_paypal(row, subscription, plan, payment, checkout)
		billing.apply_paypal(row, {**subscription, "status": "ACTIVE"}, plan, None, checkout)
		billing.apply_paypal(row, {**subscription, "status": "CANCELLED"}, plan, None, checkout)

		[paid] = self.batches("payment_confirmed")
		self.assertEqual(paid[0]["properties"]["amount"], "10.00")
		self.assertEqual(paid[0]["properties"]["billing_period"], "Monthly")
		[ended] = self.batches("auto_renew_ended")
		self.assertEqual(ended[0]["properties"]["paypal_status"], "cancelled")

	# covers: AC-14
	def test_checkout_started_after_the_link_call(self):
		plan = make_plan()
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		with patch("rarebooks_control.providers.clickpesa.create_checkout_link", return_value="https://pay"):
			billing.new_checkout(row, plan, "https://asha.rarebooks.cc/books", "hash")
		[batch] = self.batches("checkout_started")
		self.assertEqual(
			{key: batch[0]["properties"][key] for key in ("provider", "plan", "billing_period")},
			{"provider": "ClickPesa", "plan": plan.name, "billing_period": "Yearly"},
		)

	# covers: AC-14
	def test_a_failed_link_call_sends_no_checkout_started(self):
		plan = make_plan()
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		with patch("rarebooks_control.providers.clickpesa.create_checkout_link", side_effect=RuntimeError):
			with self.assertRaises(RuntimeError):
				billing.new_checkout(row, plan, "https://asha.rarebooks.cc/books", "hash")
		self.assertEqual(self.batches("checkout_started"), [])

	# covers: AC-14, AC-16, AC-17
	def test_site_ready_once_with_the_marketing_id(self):
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		self.signup(hosted_site=row.name, posthog_distinct_id=MARKETING_ID)
		onboarding.mark_ready(row.name)
		onboarding.mark_ready(row.name)
		batch = self.only("site_ready")
		self.assertEqual(batch[0]["distinct_id"], MARKETING_ID)
		self.assertEqual(batch[1]["distinct_id"], MARKETING_ID)

	# covers: AC-14
	def test_signup_failed_sends_the_kind_never_the_text_and_only_once(self):
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		signup = self.signup(hosted_site=row.name)
		with (
			patch("rarebooks_control.removal.open_discard"),
			patch("rarebooks_control.removal_mail.ops_alert"),
		):
			onboarding.fail_signup(signup, ["Secret reason for Asha Hardware"], "owner_step")
			onboarding.fail_signup(signup, ["Again"], "owner_step")
		batch = self.only("signup_failed")
		self.assertEqual(batch[0]["properties"]["reason_kind"], "owner_step")
		self.assertNotIn("Asha", json.dumps(batch))
		self.assertEqual(batch[0]["distinct_id"], "site:asha.rarebooks.cc")

	# covers: AC-14
	def test_site_removed_only_the_first_time(self):
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		case = MagicMock(site=row.name)
		with (
			patch("rarebooks_control.registry.start_domain_cleanup"),
			patch("rarebooks_control.bulk_import.clear_for_site"),
			patch("rarebooks_control.removal.frappe.db.commit"),
		):
			removal.mark_removed(case)
			removal.mark_removed(case)
		batch = self.only("site_removed")
		self.assertEqual(batch[1]["properties"]["$group_set"]["phase"], "removed")


class TestMoreCallSites(AnalyticsTestCase):
	"""The AC-14 cases and value sourcing rows the first pass left to /check verify."""

	# covers: AC-14 (signup_failed reason_kind from each caller)
	def test_a_slow_signup_fails_as_timeout(self):
		signup = self.signup(claimed_on=datetime(2026, 11, 28, 9))
		with (
			patch("rarebooks_control.onboarding.utc_now", return_value=NOW),
			patch("rarebooks_control.removal.open_discard"),
			patch("rarebooks_control.removal_mail.ops_alert"),
		):
			onboarding.fail_if_slow(signup.name)
		batch = self.only("signup_failed")
		self.assertEqual(batch[0]["properties"], {"reason_kind": "timeout"})
		# No site yet: no group, and the sign up's own id.
		self.assertEqual(len(batch), 1)
		self.assertEqual(batch[0]["distinct_id"], f"signup:{signup.name}")

	# covers: AC-14 (signup_failed reason_kind from each caller)
	def test_a_failed_domain_fails_its_signup_as_domain(self):
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		self.signup(hosted_site=row.name)
		with (
			patch("rarebooks_control.removal.open_discard"),
			patch("rarebooks_control.removal_mail.ops_alert"),
		):
			onboarding.fail_signup_of_site(row.name, ["The DNS record for Asha Hardware failed"])
		batch = self.only("signup_failed")
		self.assertEqual(batch[0]["properties"]["reason_kind"], "domain")
		self.assertNotIn("DNS record", json.dumps(batch))

	# covers: AC-14 (checkout_started, PayPal path)
	def test_a_paypal_checkout_starts_with_its_monthly_plan(self):
		plan = make_plan(
			provider="PayPal",
			currency="USD",
			amount=10,
			billing_period="Monthly",
			label="Monthly",
			paypal_plan_id="P-TEST",
		)
		row = make_site("asha.rarebooks.cc", time_zone="UTC", trial_ends_on=date(2026, 12, 12))
		with patch(
			"rarebooks_control.providers.paypal.create_subscription",
			return_value=("I-NEW", "https://paypal.example/approve"),
		):
			billing.new_checkout(row, plan, "https://asha.rarebooks.cc/books", "hash")
		[batch] = self.batches("checkout_started")
		self.assertEqual(
			{key: batch[0]["properties"][key] for key in ("provider", "plan", "billing_period")},
			{"provider": "PayPal", "plan": plan.name, "billing_period": "Monthly"},
		)

	# covers: AC-14 (is_renewal on PayPal)
	def test_a_second_paypal_payment_is_a_renewal(self):
		plan = make_plan(
			provider="PayPal",
			currency="USD",
			amount=10,
			billing_period="Monthly",
			label="Monthly",
			paypal_plan_id="P-TEST",
		)
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		checkout = self.checkout(row, plan, order_reference=None)
		subscription = {"id": "I-1", "status": "ACTIVE", "billing_info": {}}
		for moment in (datetime(2026, 11, 28, 9), datetime(2026, 12, 28, 9)):
			payment = {"time": moment, "amount": Decimal("10.00"), "currency": "USD"}
			billing.apply_paypal(row, subscription, plan, payment, checkout)
		first, second = self.batches("payment_confirmed")
		self.assertIs(first[0]["properties"]["is_renewal"], False)
		self.assertIs(second[0]["properties"]["is_renewal"], True)
		self.assertEqual(second[0]["properties"]["currency"], "USD")
		self.assertNotEqual(first[0]["uuid"], second[0]["uuid"])

	# covers: AC-14 (auto_renew_ended only on the 1 to 0 change)
	def test_auto_renew_ends_once(self):
		plan = make_plan(
			provider="PayPal",
			currency="USD",
			amount=10,
			billing_period="Monthly",
			label="Monthly",
			paypal_plan_id="P-TEST",
		)
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		checkout = self.checkout(row, plan, order_reference=None)
		for status in ("ACTIVE", "SUSPENDED", "CANCELLED"):
			billing.apply_paypal(
				row, {"id": "I-1", "status": status, "billing_info": {}}, plan, None, checkout
			)
		[ended] = self.batches("auto_renew_ended")
		self.assertEqual(ended[0]["properties"]["paypal_status"], "suspended")


class TestDaily(AnalyticsTestCase):
	def site(self, label, **values):
		return make_site(f"{label}.rarebooks.cc", **values)

	# covers: AC-15
	def test_each_site_by_its_own_day(self):
		# 22:00 UTC on 28 November is already 29 November in Dar es Salaam.
		now = datetime(2026, 11, 28, 22)
		self.site("dar", time_zone="Africa/Dar_es_Salaam", trial_ends_on=date(2026, 11, 28))
		self.site("la", time_zone="America/Los_Angeles", trial_ends_on=date(2026, 11, 27))
		self.site("paid", time_zone="UTC", trial_ends_on=date(2026, 11, 27), paid_until=date(2027, 11, 27))
		self.site("lapsed", time_zone="UTC", trial_ends_on=date(2026, 1, 1), paid_until=date(2026, 11, 25))
		self.site("pool", time_zone="UTC", trial_ends_on=date(2026, 11, 27), pool_status="Ready")
		self.site("claimed", time_zone="UTC", trial_ends_on=date(2026, 11, 27), pool_status="Claimed")
		self.site("exempt", time_zone="UTC", trial_ends_on=date(2026, 11, 27), exempt=1)

		with patch("rarebooks_control.analytics.utc_now", return_value=now):
			analytics.daily()
			analytics.daily()

		def sites(event):
			return sorted(batch[0]["properties"]["site_key"] for batch in self.batches(event))

		ended = ["claimed.rarebooks.cc", "dar.rarebooks.cc", "la.rarebooks.cc"]
		self.assertEqual(sorted(set(sites("trial_ended_unpaid"))), ended)
		self.assertEqual(sorted(set(sites("subscription_lapsed"))), ["lapsed.rarebooks.cc"])
		# A second run the same day builds the same uuids, so PostHog and the job id drop it.
		uuids = [batch[0]["uuid"] for batch in self.batches("trial_ended_unpaid")]
		self.assertEqual(len(set(uuids)), len(ended))


class TestVerifyGaps(AnalyticsTestCase):
	"""Value sourcing rows of verify.md that were still open (spec 0027 AC-13 to AC-15)."""

	# covers: AC-13 (uuid: a replayed webhook gives the same uuid)
	def test_a_replayed_clickpesa_payment_gives_the_same_uuid(self):
		plan = make_plan()
		row = make_site("asha.rarebooks.cc", time_zone="Africa/Dar_es_Salaam")
		checkout = self.checkout(row, plan)
		payment = {
			"collectedAmount": "120000",
			"collectedCurrency": "TZS",
			"createdAt": "2026-11-28T09:00:00Z",
		}
		billing.apply_clickpesa(row, checkout, payment)
		billing.apply_clickpesa(row, checkout, payment)

		uuids = {batch[0]["uuid"] for batch in self.batches("payment_confirmed")}
		self.assertEqual(len(uuids), 1)
		[(_method, kwargs), *_] = [job for job in self.jobs if job[0] == SEND]
		self.assertEqual(kwargs["job_id"], f"posthog:{uuids.pop()}")

	# covers: AC-13 (uuid: a replayed webhook gives the same uuid)
	def test_a_replayed_paypal_payment_gives_the_same_uuid(self):
		plan = make_plan(
			provider="PayPal",
			currency="USD",
			amount=10,
			billing_period="Monthly",
			label="Monthly",
			paypal_plan_id="P-TEST",
		)
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		checkout = self.checkout(row, plan, order_reference=None)
		subscription = {"id": "I-1", "status": "ACTIVE", "billing_info": {}}
		payment = {"time": datetime(2026, 11, 28, 9), "amount": Decimal("10.00"), "currency": "USD"}
		billing.apply_paypal(row, subscription, plan, payment, checkout)
		billing.apply_paypal(row, subscription, plan, payment, checkout)

		uuids = {batch[0]["uuid"] for batch in self.batches("payment_confirmed")}
		self.assertEqual(len(uuids), 1)

	# covers: AC-14 (amount, currency)
	def test_amount_edges(self):
		self.assertEqual(analytics.amount_text(Decimal("120000.5"), "TZS"), "120001")
		self.assertEqual(analytics.amount_text(Decimal("0"), "TZS"), "0")
		self.assertEqual(analytics.amount_text(Decimal("10.004"), "USD"), "10.00")
		self.assertEqual(analytics.amount_text("9.995", "USD"), "10.00")
		self.assertIsNone(analytics.amount_text(None, "USD"))

	# covers: AC-17 (funnel: an id of another form is never sent)
	def test_only_a_marketing_id_of_the_expected_form_is_kept(self):
		self.assertEqual(analytics.valid_distinct_id(MARKETING_ID), MARKETING_ID)
		for value in (None, "", 42, "has space", "a" * 65, "<script>", MARKETING_ID + "\n"):
			with self.subTest(value=value):
				self.assertIsNone(analytics.valid_distinct_id(value))

	# covers: AC-15 (daily "yesterday", "3 days ago": the day either side sends nothing)
	def test_the_daily_job_sends_only_on_the_exact_day(self):
		now = datetime(2026, 11, 28, 12)
		make_site("today.rarebooks.cc", time_zone="UTC", trial_ends_on=date(2026, 11, 28))
		make_site("two-days.rarebooks.cc", time_zone="UTC", trial_ends_on=date(2026, 11, 26))
		make_site(
			"two-paid.rarebooks.cc",
			time_zone="UTC",
			trial_ends_on=date(2026, 1, 1),
			paid_until=date(2026, 11, 26),
		)
		make_site(
			"four-paid.rarebooks.cc",
			time_zone="UTC",
			trial_ends_on=date(2026, 1, 1),
			paid_until=date(2026, 11, 24),
		)
		with patch("rarebooks_control.analytics.utc_now", return_value=now):
			analytics.daily()
		self.assertEqual(self.batches("trial_ended_unpaid"), [])
		self.assertEqual(self.batches("subscription_lapsed"), [])

	# covers: AC-15, AC-19 (control send key)
	def test_the_daily_job_with_no_key_queues_nothing(self):
		make_site("la.rarebooks.cc", time_zone="UTC", trial_ends_on=date(2026, 11, 27))
		with posthog_key("  "), patch("rarebooks_control.analytics.utc_now", return_value=NOW):
			analytics.daily()
		self.assertEqual(self.batches(), [])

	# covers: AC-15
	def test_one_broken_site_skips_only_that_site(self):
		make_site("broken.rarebooks.cc", time_zone="UTC", trial_ends_on=date(2026, 11, 27))
		make_site("fine.rarebooks.cc", time_zone="UTC", trial_ends_on=date(2026, 11, 27))
		real = analytics._daily_events

		def events(site, now):
			if site.name == "broken.rarebooks.cc":
				raise RuntimeError("broken")
			return real(site, now)

		with (
			patch("rarebooks_control.analytics._daily_events", side_effect=events),
			patch("rarebooks_control.analytics.utc_now", return_value=NOW),
		):
			analytics.daily()
		[batch] = self.batches("trial_ended_unpaid")
		self.assertEqual(batch[0]["properties"]["site_key"], "fine.rarebooks.cc")


class TestProvider(IntegrationTestCase):
	def events(self):
		return [{"event": "site_ready", "uuid": "u1", "distinct_id": "d", "timestamp": "t", "properties": {}}]

	# covers: AC-12
	def test_one_post_to_capture_v1_with_the_key_in_a_header(self):
		response = MagicMock(status_code=200, json=lambda: {"results": {"u1": {"result": "ok"}}})
		with posthog_key(), patch("requests.post", return_value=response) as post:
			posthog.send(self.events())
		[call] = post.call_args_list
		self.assertEqual(call.args[0], "https://eu.i.posthog.com/i/v1/analytics/events")
		headers = call.kwargs["headers"]
		self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
		# Capture v1 refuses a request without these four (verified against eu.i.posthog.com).
		self.assertEqual(headers["PostHog-Sdk-Info"], f"rarebooks-control/{rarebooks_control.__version__}")
		self.assertEqual(headers["PostHog-Attempt"], "1")
		self.assertEqual(str(uuid.UUID(headers["PostHog-Request-Id"])), headers["PostHog-Request-Id"])
		self.assertEqual(headers["PostHog-Request-Timestamp"], call.kwargs["json"]["created_at"])
		self.assertEqual(call.kwargs["timeout"], 10)
		self.assertIs(call.kwargs["allow_redirects"], False)
		self.assertEqual(call.kwargs["json"]["batch"], self.events())
		self.assertIsInstance(call.kwargs["json"]["created_at"], str)

	# covers: AC-12
	def test_each_request_has_its_own_request_id(self):
		response = MagicMock(status_code=200, json=lambda: {"results": {}})
		with posthog_key(), patch("requests.post", return_value=response) as post:
			posthog.send(self.events())
			posthog.send(self.events())
		first, second = (call.kwargs["headers"]["PostHog-Request-Id"] for call in post.call_args_list)
		self.assertNotEqual(first, second)

	# covers: AC-13
	def test_the_failure_line_is_kept_when_frappe_logs_only_errors(self):
		frappe.logger("rarebooks_control.analytics").setLevel(logging.ERROR)
		self.assertTrue(posthog.analytics_logger().isEnabledFor(logging.WARNING))

	# covers: AC-12, AC-19
	def test_no_key_sends_nothing(self):
		with posthog_key(None), patch("requests.post") as post:
			posthog.send(self.events())
		post.assert_not_called()

	# covers: AC-12, AC-13
	def test_failures_log_one_line_without_the_key_and_never_raise(self):
		answers = [
			requests.Timeout(),
			MagicMock(status_code=400, json=dict),
			MagicMock(status_code=200, json=lambda: {"results": {"u1": {"result": "drop", "detail": "x"}}}),
			MagicMock(status_code=200, json=lambda: {"results": {"u1": {"result": "warning"}}}),
		]
		for outcome in answers:
			with self.subTest(outcome=outcome):
				logger = MagicMock()
				kwargs = (
					{"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
				)
				with (
					posthog_key(),
					patch("requests.post", **kwargs),
					patch("frappe.logger", return_value=logger),
					patch("frappe.log_error") as log_error,
				):
					posthog.send(self.events())
				logger.warning.assert_called_once()
				self.assertNotIn(KEY, logger.warning.call_args.args[0])
				log_error.assert_not_called()

	# covers: AC-13
	def test_a_send_that_raises_inside_the_job_is_swallowed(self):
		with patch("rarebooks_control.providers.posthog.send", side_effect=RuntimeError):
			analytics.send_batch(self.events())


class TestRequestSite(OnboardingTestCase):
	# covers: AC-14, AC-17
	def test_a_valid_marketing_id_is_stored_and_sent(self):
		with posthog_key():
			self.ask(onboarding.request_site, ASK, posthog_distinct_id=MARKETING_ID)
		row = self.signup()
		self.assertEqual(row.posthog_distinct_id, MARKETING_ID)
		[(_method, kwargs)] = [job for job in self.jobs if job[0] == SEND]
		[event] = kwargs["batch"]
		self.assertEqual(event["event"], "site_requested")
		self.assertEqual(event["distinct_id"], MARKETING_ID)
		self.assertEqual(event["properties"], {})

	# covers: AC-17
	def test_an_odd_id_is_dropped_without_refusing(self):
		with posthog_key():
			status, _body = self.ask(onboarding.request_site, ASK, posthog_distinct_id="bad id; <script>")
		self.assertEqual(status, 200)
		row = self.signup()
		self.assertFalse(row.posthog_distinct_id)
		[(_method, kwargs)] = [job for job in self.jobs if job[0] == SEND]
		self.assertEqual(kwargs["batch"][0]["distinct_id"], f"signup:{row.name}")
		self.assertEqual(frappe.db.get_value(SIGNUP, {"clerk_user_id": CLERK}), row.name)
