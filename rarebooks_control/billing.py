"""Checkouts, the `go` link and the one confirm step every provider event goes through (spec 0008).

`confirm_paypal` locks the site row first, then asks the provider, then writes the checkout, the event and the site
in one transaction. The webhook, the return page and the reconcile job all call it, so they can't disagree, and nothing
changes from a webhook body alone. Lipa Namba has no provider to ask: a Billing Manager confirms it in desk
(`confirm_lipa_namba`), and any payment by the period is applied by `apply_paid_period` (spec 0053).
"""

import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import get_datetime, get_url, getdate, now_datetime
from werkzeug.utils import redirect
from werkzeug.wrappers import Response

from rarebooks_control import analytics, push
from rarebooks_control.alerts import send_ops
from rarebooks_control.providers import paypal
from rarebooks_control.signing import utc_now
from rarebooks_control.state import (
	LOCAL_ZONE,
	paid_period_end,
	parse_utc,
	paypal_paid_until,
	paypal_start_time,
	site_date,
	site_state,
	site_zone,
)

SITE = "Books Hosted Site"
CHECKOUT = "Books Checkout"
EVENT = "Books Payment Event"
GO = "rarebooks_control.billing.go"
RETURNED = "rarebooks_control.billing.returned"
COOKIE = "books_checkout"
# Browsers match a cookie path only up to a `/`, so the cookie names the return page's own path.
COOKIE_PATH = f"/api/method/{RETURNED}"
TOKEN_LIFETIME = timedelta(hours=24)
GONE = 410
# Languages a receipt is written in; any other gets English (AC-19).
RECEIPT_LANGUAGES = ("en", "sw")
BRAND_NAME = "RareBooks"
# Runs Push now and Rotate secret (spec 0008 AC-20).
BILLING_MANAGER = "Billing Manager"
# PayPal statuses that say who pays and whether it renews; any other (APPROVAL_PENDING, APPROVED) waits.
PAYPAL_SETTLED_STATUSES = ("ACTIVE", "CANCELLED", "SUSPENDED", "EXPIRED")


def go_url(token: str) -> str:
	return f"{get_url()}/api/method/{GO}?token={token}"


def returned_url() -> str:
	return f"{get_url()}/api/method/{RETURNED}"


def new_checkout(row, plan, return_url: str, token_hash: str):
	"""A `Created` PayPal checkout with its approval link (AC-4). Nothing is kept when PayPal can't be reached."""
	checkout = frappe.new_doc(CHECKOUT)
	checkout.update(
		{
			"site": row.name,
			"plan": plan.name,
			"provider": plan.provider,
			"billing_period": plan.billing_period,
			"amount": plan.amount,
			"currency": plan.currency,
			"return_url": return_url,
			"token_hash": token_hash,
			"status": "Created",
		}
	)
	paypal_plan_id = frappe.db.get_value("Books Plan", plan.name, "paypal_plan_id")
	start_time = paypal_start_time(row.trial_ends_on, row.paid_until, row.time_zone, utc_now())
	checkout.paypal_subscription_id, checkout.provider_url = paypal.create_subscription(
		paypal_plan_id, row.name, returned_url(), start_time, BRAND_NAME
	)
	checkout.insert(ignore_permissions=True)
	# After the link call: a failed call rolls back and sends nothing (spec 0027 AC-14).
	analytics.queue_event(
		"checkout_started",
		site=row,
		props={"provider": plan.provider, "plan": plan.name, "billing_period": plan.billing_period},
		moment=checkout.creation,
	)
	return checkout


def whole_amount(amount) -> str:
	return f"{Decimal(str(amount)):.0f}"


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=30, seconds=60)
def go(token: str) -> Response:
	"""Set the checkout cookie and send the payer to the provider (AC-6)."""
	from rarebooks_control.api import token_hash

	checkout = frappe.db.get_value(
		CHECKOUT,
		{
			"token_hash": token_hash(token or ""),
			"status": "Created",
			# A reuse saves the new token, so `modified` (system time, like `creation`) is when it was made.
			"modified": (">", now_datetime() - TOKEN_LIFETIME),
		},
		"provider_url",
	)
	if not checkout:
		return page(_("This payment link has expired. Start again from your books."), GONE)
	response = redirect(checkout, code=302)
	response.set_cookie(
		COOKIE,
		token,
		max_age=int(TOKEN_LIFETIME.total_seconds()),
		path=COOKIE_PATH,
		secure=True,
		httponly=True,
		samesite="Lax",
	)
	return response


def page(text: str, status: int) -> Response:
	body = (
		f"<!doctype html><meta charset=utf-8><title>RareBooks</title><p>{frappe.utils.escape_html(text)}</p>"
	)
	return Response(body, status=status, content_type="text/html; charset=utf-8")


def apply_paid_period(
	row,
	provider: str,
	reference: str,
	paid_on,
	plan_name: str,
	months: int,
	amount: Decimal | None,
	currency,
):
	"""`months` paid months on a TZS plan (spec 0053 AC-10, AC-12): the site, the analytics event and one receipt.
	Never moves `paid_until` earlier. `paid_on` is naive UTC. Any payment that doesn't renew on its own comes here.

	The site's `before_save` queues the push when a pushed field changed.
	"""
	paid_until_before = row.paid_until
	# Read before the update overwrites it (spec 0027 AC-14).
	is_renewal = bool(row.last_payment_on)
	paid_until = paid_period_end(
		row.paid_until, paid_on, row.trial_ends_on, row.time_zone or LOCAL_ZONE, months
	)
	row.update(
		{
			"paid_until": paid_until,
			"provider": provider,
			"billing_period": frappe.db.get_value("Books Plan", plan_name, "billing_period"),
			"auto_renews": 0,
			"provider_reference": reference,
			"last_payment_on": paid_on,
		}
	)
	row.save(ignore_permissions=True)
	queue_payment_confirmed(
		row, provider, plan_name, row.billing_period, amount, currency, is_renewal, paid_on, months
	)
	# One receipt for a payment that moved `paid_until` (AC-19).
	if not paid_until_before or getdate(paid_until_before) != getdate(paid_until):
		send_receipt(row, plan_name, amount, currency, months)
	return paid_until


def finish(event, outcome: str, row=None) -> str:
	event.outcome = outcome
	if row is not None:
		event.paid_until_after = row.paid_until
	event.save(ignore_permissions=True)
	return outcome


def alert_paypal_ops(subject: str, message: str, checkout=None, subscription: dict | None = None):
	"""Email `books_ops_email` at once with the checkout, the PayPal subscription and its subscriber."""
	lines = [message, *_checkout_lines(checkout)]
	if subscription:
		subscriber = subscription.get("subscriber") or {}
		name = subscriber.get("name") or {}
		payment = (subscription.get("billing_info") or {}).get("last_payment") or {}
		amount = payment.get("amount") or {}
		lines.append(
			_(
				"PayPal subscription {0} ({1}, plan {2}, site {3}), last payment {4} {5}, payer {6} {7}, {8}."
			).format(
				subscription.get("id"),
				subscription.get("status"),
				subscription.get("plan_id"),
				subscription.get("custom_id"),
				amount.get("value"),
				amount.get("currency_code"),
				name.get("given_name"),
				name.get("surname"),
				subscriber.get("email_address"),
			)
		)
	send_ops(subject, lines)


def _checkout_lines(checkout) -> list[str]:
	if checkout is None:
		return []
	return [
		_("Order {0}, site {1}, expected {2} {3}.").format(
			checkout.paypal_subscription_id or checkout.name,
			checkout.site,
			checkout.amount,
			checkout.currency,
		)
	]


def decimal_amount(value) -> Decimal | None:
	try:
		return Decimal(str(value))
	except (InvalidOperation, ValueError):
		return None


def confirm_paypal(subscription_id: str, event_name: str) -> str:
	"""Ask PayPal about the subscription and apply what it says (AC-9, AC-10, AC-11, AC-17).

	Returns the event's outcome. Raises `PayPalError` before anything is written when PayPal can't be
	reached, so the caller can answer 503 and PayPal delivers the event again.
	"""
	# A first read finds the site; the row is locked before the read that counts.
	first = paypal.get_subscription(subscription_id)
	event = frappe.get_doc(EVENT, event_name)
	if first is None:
		return finish(event, "Ignored")
	site = first.get("custom_id")
	if not isinstance(site, str) or not frappe.db.exists(SITE, site):
		alert_paypal_ops(
			_("PayPal subscription for an unknown site {0}").format(site),
			_("No hosted site has this name. Refund it, or restore the site and apply it by hand."),
			subscription=first,
		)
		return finish(event, "Unknown")

	row = frappe.get_doc(SITE, site, for_update=True)
	subscription = paypal.get_subscription(subscription_id) or first
	event.site = row.name
	checkout_name = frappe.db.get_value(CHECKOUT, {"paypal_subscription_id": subscription_id}, "name")
	checkout = frappe.get_doc(CHECKOUT, checkout_name, for_update=True) if checkout_name else None
	if checkout is None or checkout.site != row.name:
		alert_paypal_ops(
			_("PayPal subscription with no checkout for {0}").format(row.name),
			_("Nothing was changed. Check it in PayPal and settle it with a manual edit of the site."),
			checkout,
			subscription,
		)
		return finish(event, "Unknown", row)
	event.checkout = checkout.name

	status = subscription.get("status")
	payment = new_paypal_payment(subscription, row)
	if is_removed(row):
		if not payment and status != "ACTIVE":
			return finish(event, "Ignored", row)
		alert_paypal_ops(
			_("PayPal payment for a removed site {0}").format(row.name),
			_("Refund it and cancel the subscription, or restore the site and apply it by hand."),
			checkout,
			subscription,
		)
		return finish(event, "Unknown", row)

	plan = paypal_plan(subscription.get("plan_id"))
	if not plan:
		alert_paypal_ops(
			_("PayPal subscription on an unknown plan for {0}").format(row.name),
			_("No Books Plan has this PayPal plan id. Nothing was unlocked."),
			checkout,
			subscription,
		)
		return finish(event, "Mismatch", row)
	if status not in PAYPAL_SETTLED_STATUSES:
		return finish(event, "Ignored", row)

	is_current = row.provider == "PayPal" and row.provider_reference == subscription_id
	if not is_current and not adopt_subscription(row, subscription, payment, checkout):
		return finish(event, "Ignored", row)

	if payment and not payment_matches_plan(payment, plan):
		# Not reconsidered on the next event; the payment is settled by hand (AC-10, AC-14).
		row.last_payment_on = payment["time"]
		row.save(ignore_permissions=True)
		if checkout.status == "Created":
			checkout.status = "Mismatch"
			checkout.save(ignore_permissions=True)
		alert_paypal_ops(
			_("PayPal payment does not match the plan for {0}").format(row.name),
			_("Nothing was unlocked. Settle it with a manual edit of the site."),
			checkout,
			subscription,
		)
		event.amount, event.currency = payment["amount"], payment["currency"]
		return finish(event, "Mismatch", row)

	changed = apply_paypal(row, subscription, plan, payment, checkout)
	if payment:
		event.amount, event.currency = payment["amount"], payment["currency"]
	return finish(event, "Applied" if changed or payment else "Ignored", row)


def adopt_subscription(row, subscription: dict, payment: dict | None, checkout) -> bool:
	"""Whether a subscription that isn't the site's `provider_reference` may take its place (AC-9, AC-11).

	Only when the site has no live PayPal subscription, or this one is the older of two live ones, and only
	for an active subscription or one with a payment to apply. A second live one is cancelled at PayPal.
	"""
	current = live_subscription(row)
	if current is None:
		return subscription.get("status") == "ACTIVE" or bool(payment)
	if subscription.get("status") != "ACTIVE":
		return False
	newer, older = sorted((subscription, current), key=_created, reverse=True)
	paypal.cancel_subscription(newer["id"], "A second subscription for the same site")
	alert_paypal_ops(
		_("A second PayPal subscription for {0}").format(row.name),
		_(
			"The newer subscription {0} was cancelled and {1} was kept. Refund it by hand if it was charged."
		).format(newer["id"], older["id"]),
		checkout,
		newer,
	)
	return newer is current


def live_subscription(row) -> dict | None:
	"""The site's current PayPal subscription when PayPal says it is `ACTIVE` or `APPROVED`."""
	if row.provider != "PayPal" or not row.provider_reference:
		return None
	current = paypal.get_subscription(row.provider_reference)
	return current if current and current.get("status") in paypal.LIVE_STATUSES else None


def new_paypal_payment(subscription: dict, row) -> dict | None:
	"""The subscription's last payment, when it is newer than the latest one applied to the site (AC-9)."""
	last = (subscription.get("billing_info") or {}).get("last_payment") or {}
	moment = parse_utc(last.get("time"))
	if moment is None:
		return None
	if row.last_payment_on and moment <= get_datetime(row.last_payment_on):
		return None
	amount = last.get("amount") or {}
	return {
		"time": moment,
		"amount": decimal_amount(amount.get("value")),
		"currency": amount.get("currency_code"),
	}


def payment_matches_plan(payment: dict, plan) -> bool:
	"""The plan's amount and currency exactly, compared as Decimal (AC-9)."""
	return (
		payment["currency"] == plan.currency
		and payment["amount"] is not None
		and payment["amount"] == Decimal(str(plan.amount))
	)


def paypal_plan(plan_id):
	"""The Books Plan with this PayPal plan id, disabled plans included (AC-9)."""
	if not isinstance(plan_id, str) or not plan_id:
		return None
	name = frappe.db.get_value("Books Plan", {"provider": "PayPal", "paypal_plan_id": plan_id}, "name")
	return frappe.get_doc("Books Plan", name) if name else None


def apply_paypal(row, subscription: dict, plan, payment: dict | None, checkout) -> bool:
	"""Write what PayPal said. A provider never moves `paid_until` earlier (AC-10). True when a pushed
	field changed."""
	before = site_state(row)
	# Read before the update overwrites them (spec 0027 AC-14).
	is_renewal = bool(row.last_payment_on)
	auto_renewed = bool(row.auto_renews)
	row.update(
		{
			"provider": "PayPal",
			"billing_period": plan.billing_period,
			"provider_reference": subscription["id"],
			"auto_renews": 1 if subscription.get("status") == "ACTIVE" else 0,
		}
	)
	if payment:
		next_billing = parse_utc((subscription.get("billing_info") or {}).get("next_billing_time"))
		row.paid_until = paypal_paid_until(
			row.paid_until, payment["time"], next_billing, plan.billing_period, row.time_zone
		)
		row.last_payment_on = payment["time"]
		if checkout.status != "Paid":
			checkout.status = "Paid"
			checkout.paid_on = checkout.paid_on or utc_now()
			checkout.save(ignore_permissions=True)
	# BooksHostedSite.before_save bumps `state_version` and queues the push when a pushed field changed.
	changed = site_state(row) != before
	row.save(ignore_permissions=True)
	if payment:
		queue_payment_confirmed(
			row,
			"PayPal",
			plan.name,
			plan.billing_period,
			payment["amount"],
			payment["currency"],
			is_renewal,
			payment["time"],
		)
	if auto_renewed and not row.auto_renews:
		analytics.queue_event(
			"auto_renew_ended",
			site=row,
			props={"paypal_status": str(subscription.get("status") or "").lower()},
		)
	if payment and site_state(row)["paid_until"] != before["paid_until"]:
		send_receipt(row, plan.name, payment["amount"], payment["currency"])
	return changed


def queue_payment_confirmed(
	row, provider, plan, billing_period, amount, currency, is_renewal, paid_on, months: int | None = None
):
	"""RareBooks' own subscription payment, never an amount from a shop's books (spec 0027 AC-14). `months` is sent
	for a payment by the period (spec 0053 AC-12), not for PayPal."""
	props = {
		"provider": provider,
		"plan": plan,
		"billing_period": billing_period,
		"currency": currency,
		"is_renewal": is_renewal,
		"amount": analytics.amount_text(amount, currency),
	}
	if months:
		props["months"] = months
	analytics.queue_event("payment_confirmed", site=row, props=props, moment=paid_on)


def _created(subscription: dict):
	return parse_utc(subscription.get("create_time")) or utc_now()


def send_receipt(row, plan: str, amount, currency, months: int | None = None):
	"""One receipt to the owner for the payment that moved `paid_until`, in the site's language (AC-19). A
	monthly payment by the period says how many `months` it paid for (spec 0053 AC-12).

	Called inside the apply, so the Email Queue row commits with the payment: a reprocessed event finds
	`paid_until` already moved and sends nothing.
	"""
	if not row.owner_email:
		return
	lang = receipt_language(row.language)
	plan_doc = frappe.db.get_value("Books Plan", plan, ["label", "billing_period"], as_dict=True) or {}
	company = row.company_name or row.site
	lines = [
		_("Thank you. We received your payment for {0}.", lang=lang).format(company),
		_("Plan: {0}", lang=lang).format(plan_doc.get("label") or ""),
		_("Amount: {0} {1}", lang=lang).format(amount, currency),
		_("Billing period: {0}", lang=lang).format(period_label(row.billing_period, lang)),
		*(
			[_("Months paid: {0}", lang=lang).format(months)]
			if months and row.billing_period == "Monthly"
			else []
		),
		_("Paid until: {0}", lang=lang).format(getdate(row.paid_until).isoformat()),
		_("Reference: {0}", lang=lang).format(row.provider_reference),
		_("This receipt is not a tax invoice.", lang=lang),
	]
	try:
		frappe.sendmail(
			recipients=[row.owner_email],
			subject=_("Payment received for {0}", lang=lang).format(company),
			message="<br>".join(frappe.utils.escape_html(line) for line in lines),
			reference_doctype=SITE,
			reference_name=row.name,
		)
	except Exception:
		frappe.log_error(f"Billing receipt could not be queued for {row.name}")


def period_label(period, lang: str) -> str:
	"""Monthly or Yearly, translated with a context so the words elsewhere in desk keep their own."""
	if period == "Monthly":
		return _("Monthly", lang=lang, context="billing period")
	if period == "Yearly":
		return _("Yearly", lang=lang, context="billing period")
	return period or ""


def receipt_language(language) -> str:
	"""`sw`, `sw-TZ` and `sw_TZ` read as Swahili; anything else, or nothing, as English."""
	base = (language or "").replace("_", "-").split("-")[0].lower()
	return base if base in RECEIPT_LANGUAGES else "en"


def store_event(event_id: str, provider: str, event_type: str, raw: bytes):
	"""Store the delivery with no outcome yet, and commit, so a later failure still leaves it to retry."""
	event = frappe.get_doc(
		{
			"doctype": EVENT,
			"event_id": event_id,
			"provider": provider,
			"event_type": event_type[:140],
			"received_on": utc_now(),
			"raw_payload": raw.decode(errors="replace"),
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()
	return event


def open_event(event_id: str, provider: str, event_type: str, payload) -> str | None:
	"""The name of the stored event to process for a confirmation, or None when it was already processed
	or is being processed right now. Confirmations dedupe on `event_id` as webhooks do (AC-7, AC-16)."""
	event = frappe.db.get_value(EVENT, {"event_id": event_id}, ["name", "outcome"], as_dict=True)
	if event:
		return None if event.outcome else event.name
	try:
		return store_event(event_id, provider, event_type, json.dumps(payload, default=str).encode()).name
	except frappe.DuplicateEntryError:
		frappe.db.rollback()
		return None


def check_paypal(subscription_id: str) -> str | None:
	"""Ask PayPal about one subscription and apply what it says, as the webhook would (AC-12, AC-16).

	A subscription still waiting for approval has nothing to apply. Raises `PayPalError` like the webhook.
	"""
	subscription = paypal.get_subscription(subscription_id)
	if not subscription or subscription.get("status") not in PAYPAL_SETTLED_STATUSES:
		return None
	next_billing = (subscription.get("billing_info") or {}).get("next_billing_time")
	event_id = f"confirm:{subscription_id}:{subscription['status']}:{next_billing}"
	event = open_event(event_id, "PayPal", "confirm", subscription)
	return confirm_paypal(subscription_id, event) if event else None


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=30, seconds=60)
def returned(subscription_id: str | None = None) -> Response:
	"""Where the payer lands after the provider: confirm with it now, then back to the books (AC-12).

	PayPal names the subscription in the query; without it the `go` cookie finds the checkout. A provider that
	can't be reached only delays the unlock: the webhook and the reconcile job apply it later, so the payer still
	goes back.
	"""
	from rarebooks_control.api import token_hash

	fields = ["return_url", "paypal_subscription_id"]
	checkout = None
	if isinstance(subscription_id, str) and subscription_id:
		checkout = frappe.db.get_value(
			CHECKOUT, {"paypal_subscription_id": subscription_id}, fields, as_dict=True
		)
	token = frappe.request.cookies.get(COOKIE) if frappe.request else None
	if not checkout and token:
		checkout = frappe.db.get_value(CHECKOUT, {"token_hash": token_hash(token)}, fields, as_dict=True)
	if not checkout:
		return page(_("You can close this page and go back to your books."), 200)

	try:
		check_paypal(checkout.paypal_subscription_id)
		frappe.db.commit()
	except paypal.PayPalError as error:
		frappe.db.rollback()
		frappe.log_error("Billing: the return page could not confirm with the provider", str(error))
	return redirect(checkout.return_url, code=302)


def is_removed(row) -> bool:
	"""A payment for a site that is `Removed` or being dropped is stored as `Unknown`, not applied, and the
	operator is told (AC-17). A site whose case is only `Holding` is paid as normal; its case is cancelled."""
	from rarebooks_control.removal import is_dropping

	return row.status == "Removed" or is_dropping(row.name)


def billing_state(site: str) -> dict:
	"""What spec 0007's drop and cancel checks need to know about a site's billing.

	`checkout_in_last_24h` is a checkout made in the last 24 hours that is still `Created`, or one that
	became `Paid` in the last 24 hours. `payment_waiting` is a Lipa Namba payment not yet confirmed or rejected
	(spec 0053 AC-16).
	"""
	row = frappe.db.get_value(SITE, site, ["paid_until", "exempt", "auto_renews"], as_dict=True)
	if not row:
		return {
			"paid_until": None,
			"exempt": 0,
			"auto_renews": 0,
			"checkout_in_last_24h": False,
			"payment_waiting": False,
		}
	since = utc_now() - TOKEN_LIFETIME
	recent = frappe.db.exists(
		CHECKOUT, {"site": site, "status": "Created", "creation": (">", now_datetime() - TOKEN_LIFETIME)}
	) or frappe.db.exists(CHECKOUT, {"site": site, "status": "Paid", "paid_on": (">", since)})
	return {
		"paid_until": getdate(row.paid_until) if row.paid_until else None,
		"exempt": int(row.exempt or 0),
		"auto_renews": int(row.auto_renews or 0),
		"checkout_in_last_24h": bool(recent),
		"payment_waiting": payment_waiting(site),
	}


def payment_waiting(site: str, for_update: bool = False) -> bool:
	"""Whether the site has a `Reported` Lipa Namba payment, so it is never removed and gets no reminder (spec
	0053 AC-14, AC-16). `for_update` reads the latest committed rows, past this transaction's snapshot."""
	return bool(
		frappe.db.get_value(LIPA_NAMBA, {"site": site, "status": "Reported"}, "name", for_update=for_update)
	)


@frappe.whitelist(methods=["POST"])
def push_now(site: str) -> dict:
	"""Queue a push of the site's current state at once (spec 0008 AC-14). Billing Manager only (AC-20)."""
	frappe.only_for(BILLING_MANAGER)
	row = _active_site(site)
	push.queue_push(row.name)
	return {"queued": True}


def _active_site(site: str, for_update: bool = False):
	if not frappe.db.exists(SITE, site):
		frappe.throw(_("No hosted site {0}.").format(site), frappe.DoesNotExistError)
	row = frappe.get_doc(SITE, site, for_update=for_update)
	if row.status == "Removed":
		frappe.throw(_("Site {0} is removed.").format(site))
	return row


# Spec 0034: Lipa Namba payments, which have no provider API. "Ask the provider" is the Billing Manager reading
# the M-Pesa statement before Confirm; the code still locks the site row first and checks all it can (AC-16).
LIPA_NAMBA = "Books Lipa Namba Payment"
LIPA_PROVIDER = "Lipa Namba"
# A payment may be confirmed up to this long before it was reported (AC-10).
STATEMENT_WINDOW = timedelta(days=30)
AHEAD_WARNING = timedelta(days=30)
# Spec 0035 AC-13: the statement time as typed in the Confirm dialog.
STATEMENT_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
STATEMENT_FORMAT = "%Y-%m-%d %H:%M"
# Whole TZS: up to 12 digits, with an optional fraction of zeros only.
WHOLE_AMOUNT = re.compile(r"^\d{1,12}(\.0+)?$")


@frappe.whitelist(methods=["POST"])
def confirm_lipa_namba(
	name: str, amount_received: str, paid_on: str, difference_reason: str | None = None
) -> dict:
	"""Apply a checked Lipa Namba payment for the period and months on its record (spec 0034 AC-10, spec 0053).

	Lock order is the removal case, the site row, then the record (spec 0034 AC-15, spec 0053 AC-16), so a second
	confirm waits and then sees `Confirmed`. An amount that isn't the expected one needs a written reason (AC-9).
	"""
	from rarebooks_control.removal import release_drop

	frappe.only_for(BILLING_MANAGER)
	amount = whole_tzs(amount_received)
	site = frappe.db.get_value(LIPA_NAMBA, name, "site")
	if site:
		# A `Failed` removal someone retried after the payment was recorded (spec 0053 AC-16).
		release_drop(site)
	row, record = _lock_lipa_namba(name)
	if record.status not in ("Reported", "Rejected"):
		frappe.throw(_("This Lipa Namba payment is already {0}.").format(_(record.status)))
	if is_removed(row):
		frappe.throw(_("Site {0} is removed or being removed, so it can't be paid for.").format(row.name))
	if frappe.db.get_value("Books Plan", record.plan, "billing_period") != record.billing_period:
		frappe.throw(
			_("The plan of this payment isn't {0}. Change its billing period and save it first.").format(
				_(record.billing_period)
			)
		)
	_refuse_live_paypal(row)
	paid_on_utc = statement_time(paid_on, row.time_zone)
	if paid_on_utc > utc_now():
		frappe.throw(_("The payment time is in the future."))
	if paid_on_utc < get_datetime(record.reported_on) - STATEMENT_WINDOW:
		frappe.throw(_("The payment time is more than 30 days before the payment was reported."))
	expected = Decimal(str(record.amount_expected)).quantize(Decimal(1))
	reason = (difference_reason or "").strip() if amount != expected else ""
	if amount != expected and not reason:
		frappe.throw(
			_(
				"The amount received, {0} {1}, is not the expected {2} {1}. Write a reason to confirm it anyway."
			).format(whole_amount(amount), record.currency, whole_amount(expected))
		)

	confirmed_on = utc_now()
	payload = {
		**record.as_dict(convert_dates_to_str=True),
		"amount_received": str(amount),
		"difference_reason": reason or None,
		"confirmed_by": frappe.session.user,
	}
	event = frappe.get_doc(
		{
			"doctype": EVENT,
			"event_id": f"lipa:{record.name}",
			"provider": LIPA_PROVIDER,
			"event_type": "lipa_namba_confirmed",
			"received_on": confirmed_on,
			"raw_payload": json.dumps(payload, default=str),
			"site": row.name,
			"amount": amount,
			"currency": record.currency,
		}
	).insert(ignore_permissions=True)
	apply_paid_period(
		row,
		LIPA_PROVIDER,
		record.transaction_id,
		paid_on_utc,
		record.plan,
		record.months,
		amount,
		record.currency,
	)
	finish(event, "Applied", row)
	record.update(
		{
			"status": "Confirmed",
			"amount_received": amount,
			"difference_reason": reason or None,
			"paid_on": paid_on_utc,
			"confirmed_by": frappe.session.user,
			"confirmed_on": confirmed_on,
			"payment_event": event.name,
		}
	)
	record.flags.lipa_namba_write = True
	record.save(ignore_permissions=True)
	return {"status": record.status, "paid_until": str(getdate(row.paid_until))}


@frappe.whitelist(methods=["GET", "POST"])
def preview_lipa_namba(name: str, paid_on: str) -> dict:
	"""The `paid_until` a confirm would set, and whether the site is already paid well ahead (spec 0034 AC-10).
	Reads only."""
	frappe.only_for(BILLING_MANAGER)
	record = frappe.db.get_value(LIPA_NAMBA, name, ["site", "months"], as_dict=True)
	if not record:
		frappe.throw(_("No Lipa Namba payment {0}.").format(name), frappe.DoesNotExistError)
	row = frappe.get_doc(SITE, record.site)
	zone = row.time_zone or LOCAL_ZONE
	paid_until = paid_period_end(
		row.paid_until, statement_time(paid_on, zone), row.trial_ends_on, zone, record.months
	)
	today = site_date(utc_now(), zone)
	ahead = bool(row.paid_until) and getdate(row.paid_until) > today + AHEAD_WARNING
	return {"paid_until": str(paid_until), "already_ahead": ahead}


@frappe.whitelist(methods=["POST"])
def reject_lipa_namba(name: str, reason: str) -> dict:
	"""Mark a reported payment `Rejected` and tell the owner why. Billing is untouched (spec 0034 AC-12)."""
	frappe.only_for(BILLING_MANAGER)
	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("Give a reason for the rejection."))
	row, record = _lock_lipa_namba(name)
	if record.status != "Reported":
		frappe.throw(_("Only a reported Lipa Namba payment can be rejected."))
	record.status, record.reject_reason = "Rejected", reason
	record.flags.lipa_namba_write = True
	record.save(ignore_permissions=True)
	_send_rejection(row, record)
	return {"status": record.status}


def _lock_lipa_namba(name: str):
	"""The site row, then the record, both locked until commit (spec 0034 AC-15)."""
	site = frappe.db.get_value(LIPA_NAMBA, name, "site")
	if not site:
		frappe.throw(_("No Lipa Namba payment {0}.").format(name), frappe.DoesNotExistError)
	row = frappe.get_doc(SITE, site, for_update=True)
	return row, frappe.get_doc(LIPA_NAMBA, name, for_update=True)


def _refuse_live_paypal(row):
	from rarebooks_control.api import _has_live_subscription

	try:
		live = _has_live_subscription(row)
	except paypal.PayPalError:
		frappe.throw(_("Couldn't ask PayPal about this site's subscription. Try again."))
	if live:
		frappe.throw(
			_("Site {0} has a live PayPal subscription. Cancel it before confirming.").format(row.name)
		)


def whole_tzs(value) -> Decimal:
	"""A typed amount as whole TZS: commas and spaces are ignored; text, a fraction, zero or less are refused
	(spec 0034 AC-11)."""
	text = str(value or "").replace(",", "").replace(" ", "")
	# Plain digits only, so an exponent or a huge number can't reach the Decimal maths.
	if not WHOLE_AMOUNT.match(text) or not int(text.split(".")[0]):
		frappe.throw(_("Type the amount received as whole shillings, for example 120,000."))
	return Decimal(text.split(".")[0])


def statement_time(value, time_zone):
	"""The time on the M-Pesa statement, typed in the site's own zone (else Dar es Salaam), as naive UTC.

	Spec 0035 AC-13: only `YYYY-MM-DD HH:mm` is read, exactly as typed, never through a desk Datetime control
	that would shift it by the Billing Manager's own User time zone.
	"""
	text = value.strip() if isinstance(value, str) else ""
	try:
		moment = datetime.strptime(text, STATEMENT_FORMAT) if STATEMENT_PATTERN.match(text) else None
	except ValueError:
		moment = None
	if not moment:
		frappe.throw(_("Write the time as YYYY-MM-DD HH:mm, as on the M-Pesa statement."))
	zone = site_zone(time_zone or LOCAL_ZONE)
	return moment.replace(tzinfo=zone).astimezone(UTC).replace(tzinfo=None)


def _send_rejection(row, record):
	"""One queued email to the owner, in the site's language, with the reason (spec 0034 AC-12)."""
	if not row.owner_email:
		return
	lang = receipt_language(row.language)
	company = row.company_name or row.site
	lines = [
		_("We couldn't confirm the M-Pesa payment {0} for {1}.", lang=lang).format(
			record.transaction_id, company
		),
		_("Reason: {0}", lang=lang).format(record.reject_reason),
		_("Send us your M-Pesa message again on WhatsApp or in the support chat.", lang=lang),
	]
	try:
		frappe.sendmail(
			recipients=[row.owner_email],
			subject=_("Your Lipa Namba payment couldn't be confirmed", lang=lang),
			message="<br>".join(frappe.utils.escape_html(line) for line in lines),
			reference_doctype=LIPA_NAMBA,
			reference_name=record.name,
		)
	except Exception:
		frappe.log_error(f"Lipa Namba rejection email could not be queued for {row.name}")
