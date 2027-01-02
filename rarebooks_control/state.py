"""A hosted site's billing state, the six fields every push and pull carries, and its date rules (spec 0008)."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.relativedelta import relativedelta
from frappe.utils import getdate

PUSH_FIELDS = ("paid_until", "provider", "billing_period", "auto_renews", "provider_reference", "exempt")
ONE_DAY = timedelta(days=1)
# Days a site works after `paid_until`. The customer app has its own copy in `subscription/clock.py`; a test in
# each repo pins it (spec 0053).
GRACE_DAYS = 7
# How long before `paid_until` the renew notice starts, by billing period: the same days as the customer clock
# (spec 0053 AC-13).
RENEW_NOTICE_DAYS = {"Monthly": 7, "Yearly": 14}
# A Tanzanian shop's zone when the site sent none (spec 0053 AC-10).
LOCAL_ZONE = "Africa/Dar_es_Salaam"


def site_state(row) -> dict:
	"""The six pushed fields, in the form the customer site checks (spec 0005)."""
	paid_until = row.paid_until
	return {
		"paid_until": str(getdate(paid_until)) if paid_until else None,
		"provider": row.provider or None,
		"billing_period": row.billing_period or None,
		"auto_renews": int(row.auto_renews or 0),
		"provider_reference": row.provider_reference or None,
		"exempt": int(row.exempt or 0),
	}


def site_zone(time_zone) -> ZoneInfo:
	"""The site's time zone; UTC when empty or not a valid IANA name, never an error (spec 0005 AC-18)."""
	if not isinstance(time_zone, str) or not time_zone:
		return ZoneInfo("UTC")
	try:
		return ZoneInfo(time_zone)
	except (ZoneInfoNotFoundError, ValueError):
		return ZoneInfo("UTC")


def site_moment(utc_moment: datetime, time_zone) -> datetime:
	"""The site's own clock at a naive UTC moment."""
	return utc_moment.replace(tzinfo=UTC).astimezone(site_zone(time_zone))


def site_date(utc_moment: datetime, time_zone) -> date:
	"""The site's day at a naive UTC moment."""
	return site_moment(utc_moment, time_zone).date()


def paid_period_end(old_paid_until, paid_on: datetime, trial_ends_on, time_zone, months: int) -> date:
	"""The last day `months` months bought by a payment made at `paid_on` cover (spec 0053 AC-10).

	The period starts on the later of the day after the trial and, for a site that paid before, the day after the
	old end when it paid within the grace days, else the day it paid. A late payment inside grace buys no free
	days, and a slow confirmation costs none, since `paid_on` is the time on the statement. Never earlier than the
	old end.
	"""
	start = site_date(paid_on, time_zone)
	old_end = getdate(old_paid_until) if old_paid_until else None
	if old_end and start <= old_end + timedelta(days=GRACE_DAYS):
		start = old_end + ONE_DAY
	if trial_ends_on:
		start = max(start, getdate(trial_ends_on) + ONE_DAY)
	end = add_months(start, months)
	return max(end, old_end) if old_end else end


def add_months(start: date, months: int) -> date:
	"""The last day of `months` months from `start`. When the target month has no such day, its last day counts
	in full, so nobody loses days: 31 January plus 1 month ends on 28 February (spec 0053 AC-11)."""
	end = start + relativedelta(months=months)
	return end - ONE_DAY if end.day == start.day else end


PERIODS = {"Monthly": relativedelta(months=1), "Yearly": relativedelta(years=1)}
# PayPal counts its billing days on the Pacific calendar and charges at about 10:00 UTC on the Pacific date
# of `start_time` (sandbox run 2026-11-19, spec 0008 amendment "PayPal billing dates").
PAYPAL_ZONE = "America/Los_Angeles"
# Noon leaves 8 hours either side of the Pacific day, so a daylight saving shift can't move the charge day.
PAYPAL_START_HOUR = time(12)


def paypal_start_time(trial_ends_on, paid_until, time_zone, now: datetime) -> str | None:
	"""12:00 Pacific on the later of the day after the trial and the day after `paid_until`, as UTC `Z`;
	None when there is no such day, or it is not later than the site's today, so PayPal charges at approval
	(spec 0008 AC-4). `now` is naive UTC.
	"""
	days = [getdate(value) + ONE_DAY for value in (trial_ends_on, paid_until) if value]
	if not days:
		return None
	day = max(days)
	if day <= site_date(now, time_zone):
		return None
	start = datetime.combine(day, PAYPAL_START_HOUR, tzinfo=ZoneInfo(PAYPAL_ZONE)).astimezone(UTC)
	return start.strftime("%Y-%m-%dT%H:%M:%SZ")


def paypal_paid_until(
	old_paid_until,
	last_payment_on: datetime,
	next_billing_on: datetime | None,
	billing_period: str,
	time_zone,
) -> date:
	"""The smaller of (the next billing day in the site's zone) and (the payment's Pacific day plus one
	period), never earlier than the old end (spec 0008 AC-9, AC-10). The charge day counts as paid, so a
	renewing site never reads as grace on the morning before PayPal charges. Moments are naive UTC."""
	paid_until = site_date(last_payment_on, PAYPAL_ZONE) + PERIODS[billing_period]
	if next_billing_on:
		paid_until = min(paid_until, site_date(next_billing_on, time_zone))
	if old_paid_until:
		paid_until = max(paid_until, getdate(old_paid_until))
	return paid_until


def parse_utc(value) -> datetime | None:
	"""Naive UTC for a provider timestamp such as `2026-12-09T08:00:00Z`; None when missing or bad."""
	if not isinstance(value, str) or not value:
		return None
	try:
		moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
	except ValueError:
		return None
	if moment.tzinfo is None:
		return None
	return moment.astimezone(UTC).replace(tzinfo=None)
