"""Spec 0008 signed endpoints: `get_state` (AC-2, and spec 0011 AC-5's config refusal), `create_checkout`
(AC-3, AC-5) and the `go` link (AC-6). Registration moved to `registry.py` (spec 0010 AC-10)."""

import hashlib
from datetime import datetime, timedelta
from itertools import count
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, now_datetime

from rarebooks_control import api, billing
from rarebooks_control.providers.paypal import PayPalError
from rarebooks_control.tests.control import (
	PAYPAL_LINK,
	answer,
	call,
	get,
	issued,
	make_paypal_plan,
	make_plan,
	reset_billing,
)
from rarebooks_control.tests.data_model import make_site

SITE = "Books Hosted Site"


def site_body(site, **values):
	return {
		"site": site,
		"issued_at": issued(),
		"trial_ends_on": "2026-12-08",
		"time_zone": "Africa/Dar_es_Salaam",
		"language": "sw",
		"company_name": "Duka la Mama",
		**values,
	}


def checkout_body(site, **values):
	values = {
		"provider": "PayPal",
		"billing_period": "Monthly",
		"return_url": f"https://{site}/books/subscription?checkout=returned",
		**values,
	}
	return site_body(site, **values)


class IntegrationTestGetState(IntegrationTestCase):
	def setUp(self):
		reset_billing()
		frappe.db.delete("Books Plan")
		make_plan(label="Yearly")
		make_plan(amount=1000, label="Launch check", test_only=1)
		make_plan(
			provider="PayPal",
			billing_period="Monthly",
			currency="USD",
			amount=9,
			paypal_plan_id="P-M",
			label="Monthly",
		)
		make_plan(
			provider="PayPal",
			billing_period="Yearly",
			currency="USD",
			amount=90,
			paypal_plan_id="P-Y",
			enabled=0,
		)

	def test_answers_the_state_with_the_echo_and_plans_signed_with_the_site_secret(self):
		# covers: AC-2
		row = make_site(
			"state.rarebooks.app", paid_until="2027-12-08", provider="Lipa Namba", billing_period="Yearly"
		)
		secret = row.get_password("control_secret")
		body = site_body(row.name)
		response = call(api.get_state, body, secret)
		data = answer(response, secret)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(
			data["state"],
			{
				"paid_until": "2027-12-08",
				"provider": "Lipa Namba",
				"billing_period": "Yearly",
				"auto_renews": 0,
				"provider_reference": None,
				"exempt": 0,
				"issued_at": body["issued_at"],
			},
		)
		# Disabled plans are left out, and the test plan is not offered to this site.
		self.assertEqual(
			sorted((plan["provider"], plan["label"], plan["amount"]) for plan in data["plans"]),
			[("Lipa Namba", "Yearly", 400000), ("PayPal", "Monthly", 9)],
		)
		self.assertEqual(api.json_amount(9.5, "USD"), 9.5)
		self.assertIsInstance(api.json_amount(120000.0, "TZS"), int)

	def test_stores_the_site_facts(self):
		# covers: AC-2, AC-21
		row = make_site("facts.rarebooks.app")
		call(api.get_state, site_body(row.name), row.get_password("control_secret"))
		row.reload()
		self.assertEqual(
			(str(row.trial_ends_on), row.time_zone, row.language, row.company_name),
			("2026-12-08", "Africa/Dar_es_Salaam", "sw", "Duka la Mama"),
		)

	def test_a_test_plan_replaces_the_real_one_for_a_site_that_allows_them(self):
		# covers: AC-2
		row = make_site("tester.rarebooks.app", allow_test_plans=1)
		data = answer(call(api.get_state, site_body(row.name), row.get_password("control_secret")))
		lipa_namba = [plan for plan in data["plans"] if plan["provider"] == "Lipa Namba"]
		self.assertEqual([(plan["label"], plan["amount"]) for plan in lipa_namba], [("Launch check", 1000)])

	def test_bad_signature_stale_unknown_or_removed_gets_401(self):
		# covers: AC-2
		row = make_site("auth.rarebooks.app")
		removed = make_site("removed.rarebooks.app", status="Removed")
		secret = row.get_password("control_secret")
		cases = {
			"bad signature": (site_body(row.name), "wrong"),
			"stale": (site_body(row.name, issued_at=issued(timedelta(minutes=-6))), secret),
			"unknown": (site_body("nobody.rarebooks.app"), secret),
			"removed": (site_body(removed.name), removed.get_password("control_secret")),
		}
		for name, (body, key) in cases.items():
			with self.subTest(name):
				response = call(api.get_state, body, key)
				self.assertEqual((response.status_code, response.get_data()), (401, b"{}"))

	def test_a_site_whose_config_isnt_active_gets_a_signed_409_that_isnt_a_signature_failure(self):
		# covers: spec 0011 AC-5
		for config_status in ("Pending", "Failed"):
			with self.subTest(config_status):
				row = make_site(f"{config_status.lower()}.rarebooks.app", config_status=config_status)
				secret = row.get_password("control_secret")
				with patch("rarebooks_control.signing.note_signature_failure") as noted:
					response = call(api.get_state, site_body(row.name), secret)
				self.assertEqual(response.status_code, 409)
				self.assertEqual(answer(response, secret), {"refusal": "config_pending"})
				noted.assert_not_called()
				self.assertIsNone(frappe.db.get_value(SITE, row.name, "company_name"), "no fact is stored")
				# Without a valid secret it is still a 401.
				self.assertEqual(call(api.get_state, site_body(row.name), "wrong").status_code, 401)

	def test_31st_call_in_a_minute_for_one_site_is_refused(self):
		# covers: AC-22 (per site, not per IP: every site calls from the hosting server's one IP)
		rows = [make_site(f"rl{number}.rarebooks.app") for number in range(2)]
		secrets = [row.get_password("control_secret") for row in rows]
		with (
			patch("rarebooks_control.signing.utc_now", return_value=datetime(2026, 11, 18, 12)),
			patch("rarebooks_control.tests.control.utc_now", return_value=datetime(2026, 11, 18, 12)),
		):
			for _ in range(30):
				self.assertEqual(call(api.get_state, site_body(rows[0].name), secrets[0]).status_code, 200)
			self.assertEqual(call(api.get_state, site_body(rows[0].name), secrets[0]).status_code, 429)
			self.assertEqual(call(api.get_state, site_body(rows[1].name), secrets[1]).status_code, 200)


class IntegrationTestCreateCheckout(IntegrationTestCase):
	def setUp(self):
		reset_billing()
		frappe.db.delete("Books Plan")
		self.plan = make_paypal_plan()
		numbers = count(1)
		patcher = patch(
			"rarebooks_control.providers.paypal.create_subscription",
			side_effect=lambda *_args: (f"I-NEW{next(numbers)}", PAYPAL_LINK),
		)
		self.create = patcher.start()
		self.addCleanup(patcher.stop)

	def test_only_paypal_has_a_checkout(self):
		# covers: spec 0053 AC-7
		make_plan()
		row = make_site("tz.rarebooks.app")
		secret = row.get_password("control_secret")
		for provider in ("Lipa Namba", "Other", None):
			with self.subTest(provider=provider):
				body = checkout_body(row.name, provider=provider, billing_period="Yearly")
				response = call(api.create_checkout, body, secret)
				self.assertEqual((response.status_code, answer(response, secret)), (400, {}))
		self.create.assert_not_called()

	def test_checkout_and_go_link(self):
		# covers: AC-3, AC-6
		row = make_site("buy.rarebooks.app")
		secret = row.get_password("control_secret")
		response = call(api.create_checkout, checkout_body(row.name), secret)
		self.assertEqual(response.status_code, 200)
		url = answer(response, secret)["checkout_url"]
		self.assertRegex(url, r"/api/method/rarebooks_control\.billing\.go\?token=[\w-]+$")

		checkout = frappe.get_last_doc("Books Checkout", filters={"site": row.name})
		self.assertEqual(
			(checkout.status, checkout.provider, checkout.amount, checkout.currency, checkout.provider_url),
			("Created", "PayPal", 9, "USD", PAYPAL_LINK),
		)
		self.create.assert_called_once()

		token = url.rsplit("=", 1)[1]
		self.assertEqual(checkout.token_hash, hashlib.sha256(token.encode()).hexdigest())
		go = get(billing.go, token=token)
		self.assertEqual((go.status_code, go.headers["Location"]), (302, PAYPAL_LINK))
		cookie = go.headers["Set-Cookie"]
		for part in (f"books_checkout={token}", "HttpOnly", "Secure", "SameSite=Lax", "Max-Age=86400"):
			self.assertIn(part, cookie)
		self.assertIn("Path=/api/method/rarebooks_control.billing.returned", cookie)

	def test_a_recent_unpaid_checkout_is_reused_with_a_new_token(self):
		# covers: AC-3
		row = make_site("again.rarebooks.app")
		secret = row.get_password("control_secret")
		first = answer(call(api.create_checkout, checkout_body(row.name), secret))["checkout_url"]
		second = answer(call(api.create_checkout, checkout_body(row.name), secret))["checkout_url"]
		self.assertEqual(frappe.db.count("Books Checkout", {"site": row.name}), 1)
		self.assertEqual(self.create.call_count, 1)
		self.assertNotEqual(first, second)
		self.assertEqual(get(billing.go, token=first.rsplit("=", 1)[1]).status_code, 410)
		self.assertEqual(get(billing.go, token=second.rsplit("=", 1)[1]).status_code, 302)

	def test_an_old_or_unknown_token_answers_410(self):
		# covers: AC-6
		row = make_site("late.rarebooks.app")
		url = answer(call(api.create_checkout, checkout_body(row.name), row.get_password("control_secret")))[
			"checkout_url"
		]
		token = url.rsplit("=", 1)[1]
		checkout = frappe.get_last_doc("Books Checkout", filters={"site": row.name})
		frappe.db.set_value(
			"Books Checkout",
			checkout.name,
			"modified",
			add_to_date(now_datetime(), hours=-25),
			update_modified=False,
		)
		for value in (token, "unknown-token"):
			with self.subTest(token=value):
				response = get(billing.go, token=value)
				self.assertEqual(response.status_code, 410)
				self.assertIn(b"This payment link has expired", response.get_data())

	def test_refuses_a_plan_that_is_not_offered(self):
		# covers: AC-5
		row = make_site("noplan.rarebooks.app")
		secret = row.get_password("control_secret")
		frappe.db.set_value("Books Plan", self.plan.name, "test_only", 1)
		response = call(api.create_checkout, checkout_body(row.name), secret)
		self.assertEqual(response.status_code, 409)
		self.assertEqual(answer(response, secret), {"refusal": "plan_not_offered"})
		self.assertFalse(frappe.db.exists("Books Checkout", {"site": row.name}))

	def test_a_return_url_off_the_site_host_gets_400(self):
		# covers: AC-5 (no open redirect)
		row = make_site("host.rarebooks.app")
		for url in ("https://evil.example.com/books", "http://host.rarebooks.app/books"):
			with self.subTest(url=url):
				response = call(
					api.create_checkout,
					checkout_body(row.name, return_url=url),
					row.get_password("control_secret"),
				)
				self.assertEqual(response.status_code, 400)

	def test_a_provider_failure_answers_a_signed_502_and_a_retry_works(self):
		# covers: AC-5 (every signed answer goes through signed_response)
		works = self.create.side_effect
		self.create.side_effect = PayPalError("timeout")
		row = make_site("down.rarebooks.app")
		secret = row.get_password("control_secret")
		response = call(api.create_checkout, checkout_body(row.name), secret)
		self.assertEqual(response.status_code, 502)
		answer(response, secret)
		self.assertFalse(frappe.db.exists("Books Checkout", {"site": row.name}))
		self.create.side_effect = works
		# The failed call rolled this test's own uncommitted rows back with it, so the plan and the shop are made
		# again before the retry. A plan left committed by an earlier run is still there.
		if not frappe.db.exists("Books Plan", {"provider": "PayPal"}):
			make_paypal_plan()
		row = make_site("down.rarebooks.app") if not frappe.db.exists(SITE, row.name) else row
		secret = row.get_password("control_secret")
		self.assertEqual(call(api.create_checkout, checkout_body(row.name), secret).status_code, 200)

	def test_changed_plan_price_creates_a_fresh_provider_checkout(self):
		# covers: AC-3
		row = make_site("repriced.rarebooks.app")
		secret = row.get_password("control_secret")
		call(api.create_checkout, checkout_body(row.name), secret)
		frappe.db.set_value("Books Plan", self.plan.name, "amount", 10)
		response = call(api.create_checkout, checkout_body(row.name), secret)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(self.create.call_count, 2)
		checkout = frappe.get_last_doc("Books Checkout", filters={"site": row.name})
		self.assertEqual(checkout.amount, 10)
