"""The business lifecycle in PostHog: sign up, trial, checkout, payment, lapse and removal (spec 0027).

`queue_event` builds the whole batch at once, in the caller's transaction and from the row it holds, and hands
it to a job that runs after commit. The job re-reads nothing, so a rolled back write sends nothing and a later
change can't leak into an earlier event. PostHog failing never touches billing, a signed answer or an email
(AC-13). No email, person's name or company name is ever sent; the site's public address is the shop id.
"""

import re
import uuid
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import frappe
from frappe.utils import get_datetime, getdate

from rarebooks_control import attribution
from rarebooks_control.providers import posthog
from rarebooks_control.signing import utc_now
from rarebooks_control.state import GRACE_DAYS, site_date

SITE = "Books Hosted Site"
# The marketing site's anonymous id, as posthog-js writes it (AC-17). Matched whole with `fullmatch`,
# since a `$` would let a trailing newline through.
DISTINCT_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
# A fixed namespace, so the same moment always gives the same event uuid and PostHog drops a rerun (AC-13).
NAMESPACE = uuid.UUID("4f1c2b8e-2a7d-5e43-9b0a-27c0e5d6a1f3")
# Room for a late PayPal renewal before a lapse counts (AC-15).
LAPSE_DAYS = 3
# Paying by hand during grace is normal for Lipa Namba, so a lapse counts from the first day after it (spec 0053).
LIPA_LAPSE_DAYS = GRACE_DAYS + 1
CENT = Decimal("0.01")


def queue_event(
	event: str,
	site=None,
	signup=None,
	props: dict | None = None,
	moment: datetime | None = None,
	local_date: date | None = None,
):
	"""Send `event` after the caller's transaction commits. `site` is the Books Hosted Site row the caller
	holds, or its name when the caller holds none (read here, inside the guard), and `signup` the Books Signup
	row when there is no site yet. `moment` (naive UTC) or `local_date` makes the event uuid, so the same moment
	never counts twice. Never raises (AC-13)."""
	if not posthog.is_configured():
		return
	try:
		if isinstance(site, str):
			site = frappe.get_doc(SITE, site)
		batch = build_batch(event, site, signup, props or {}, moment or utc_now(), local_date)
		frappe.enqueue(
			"rarebooks_control.analytics.send_batch",
			queue="short",
			enqueue_after_commit=True,
			job_id=f"posthog:{batch[0]['uuid']}",
			deduplicate=True,
			batch=batch,
		)
	except Exception as error:
		_logger().warning(f"PostHog {event} was not queued: {type(error).__name__}")


def send_batch(batch: list[dict]):
	"""The job: the batch as it was built, sent once, never retried (AC-13)."""
	try:
		posthog.send(batch)
	except Exception as error:
		_logger().warning(f"PostHog send failed: {type(error).__name__}")


def build_batch(
	event: str, site, signup, props: dict, moment: datetime, local_date: date | None
) -> list[dict]:
	"""The event and, for a site, its `$groupidentify`, as plain JSON (AC-16)."""
	moment = get_datetime(moment)
	key = f"{event}:{site.name if site else signup.name}:{local_date or moment.isoformat()}"
	event_uuid = str(uuid.uuid5(NAMESPACE, key))
	timestamp = posthog.rfc3339(moment)
	properties = dict(props)
	if site is None:
		distinct_id = valid_distinct_id(signup.get("posthog_distinct_id")) or f"signup:{signup.name}"
		return [_event(event, event_uuid, distinct_id, timestamp, properties)]

	# One read of the site's Books Signup gives both the person and the campaign (spec 0037 AC-7). A failed
	# read sends the event with no `acquisition_*` at all, never a wrong "none".
	try:
		site_signup = attribution.site_signup(site.name)
		properties.update(attribution.acquisition(site_signup))
	except Exception as error:
		site_signup = None
		_logger().warning(f"PostHog {event} has no campaign: {type(error).__name__}")
	stored = site_signup.posthog_distinct_id if site_signup else None
	distinct_id = valid_distinct_id(stored) or f"site:{site.name}"
	properties.update({"$groups": {"site": site.name}, "site_key": site.name})
	group = {
		"$group_type": "site",
		"$group_key": site.name,
		"$group_set": group_properties(site),
	}
	group_uuid = str(uuid.uuid5(NAMESPACE, f"$groupidentify:{key}"))
	return [
		_event(event, event_uuid, distinct_id, timestamp, properties),
		_event("$groupidentify", group_uuid, distinct_id, timestamp, group),
	]


def group_properties(site) -> dict:
	"""The site group's properties, from the row as the caller holds it (AC-16)."""
	return {
		"phase": phase(site),
		"provider": site.provider or None,
		"billing_period": site.billing_period or None,
		"auto_renews": int(site.auto_renews or 0),
		"exempt": int(site.exempt or 0),
		"trial_ends_on": _date_text(site.trial_ends_on),
		"paid_until": _date_text(site.paid_until),
		"time_zone": site.time_zone or None,
		"created_on": str(site.creation) if site.creation else None,
	}


def phase(site, today: date | None = None) -> str:
	"""Derived each time, never stored: removed, exempt, paid, trial or lapsed (AC-16)."""
	today = today or site_date(utc_now(), site.time_zone)
	if site.status == "Removed":
		return "removed"
	if site.exempt:
		return "exempt"
	if site.paid_until and getdate(site.paid_until) >= today:
		return "paid"
	if site.trial_ends_on and getdate(site.trial_ends_on) >= today:
		return "trial"
	return "lapsed"


def valid_distinct_id(value) -> str | None:
	"""The marketing anonymous id when it has the expected form, else None (AC-17)."""
	return value if isinstance(value, str) and DISTINCT_ID.fullmatch(value) else None


def amount_text(amount, currency: str | None) -> str | None:
	"""Whole TZS, or 2 decimals rounded half up for any other currency, as a string (AC-14)."""
	if amount is None:
		return None
	value = Decimal(str(amount))
	if currency == "TZS":
		return f"{value.quantize(Decimal(1), rounding=ROUND_HALF_UP):.0f}"
	return f"{value.quantize(CENT, rounding=ROUND_HALF_UP):.2f}"


def daily():
	"""The date events of AC-15, once a day: trials that ended yesterday unpaid, and paid periods that ended 3
	days ago (8 for Lipa Namba), each in the site's own zone. Unclaimed pool sites and exempt sites are left out. One site failing
	skips only that site."""
	if not posthog.is_configured():
		return
	now = utc_now()
	for name in frappe.get_all(
		SITE,
		filters={"status": "Active", "exempt": 0},
		or_filters=[["pool_status", "is", "not set"], ["pool_status", "=", "Claimed"]],
		pluck="name",
	):
		try:
			_daily_events(frappe.get_doc(SITE, name), now)
		except Exception as error:
			_logger().warning(f"PostHog daily events skipped a site: {type(error).__name__}")


def _daily_events(site, now: datetime):
	today = site_date(now, site.time_zone)
	if (
		site.trial_ends_on
		and not site.paid_until
		and getdate(site.trial_ends_on) == today - timedelta(days=1)
	):
		queue_event("trial_ended_unpaid", site=site, moment=now, local_date=today)
	lapse_days = LIPA_LAPSE_DAYS if site.provider == "Lipa Namba" else LAPSE_DAYS
	if site.paid_until and getdate(site.paid_until) == today - timedelta(days=lapse_days):
		queue_event("subscription_lapsed", site=site, moment=now, local_date=today)


def _event(event: str, event_uuid: str, distinct_id: str, timestamp: str, properties: dict) -> dict:
	# Every field a string except `properties`, an object and never null (AC-12).
	return {
		"event": event,
		"uuid": event_uuid,
		"distinct_id": distinct_id,
		"timestamp": timestamp,
		"properties": properties,
	}


def _date_text(value) -> str | None:
	return str(getdate(value)) if value else None


def _logger():
	return posthog.analytics_logger()
