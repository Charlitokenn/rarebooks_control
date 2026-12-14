"""Campaign attribution: the tags of a shop's first tagged visit to rarebooks.cc (spec 0037).

One cleaning rule (AC-3), the same as `src/lib/attribution.ts` in rarebooks-site; both are tested against
`tests/attribution-cases.json`, kept byte for byte identical in both repos. Tag values come from links anyone
can craft, so nothing here trusts them, and nothing here ever raises: attribution must never fail a sign up
or an event (AC-13).
"""

import json
import re
from datetime import datetime, timedelta

import frappe
from frappe.utils import get_datetime

from rarebooks_control.signing import utc_now

SIGNUP = "Books Signup"
TAGS = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
# Only ASCII whitespace is trimmed, so Python and the Worker agree on every input.
SPACE = " \t\n\r\f\v"
# Matched whole with `fullmatch`, since a `$` would let a trailing newline through.
TAG_VALUE = re.compile(r"[a-z0-9._-]{1,100}")
# ISO 8601 in UTC with an explicit Z, up to milliseconds: the form `Date.toISOString()` writes.
FIRST_SEEN = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,3}))?Z")
MAX_AHEAD = timedelta(days=1)
MAX_AGE = timedelta(days=120)
# The event property that says a site has no known campaign (AC-7).
NONE = "none"


def clean_tag(value) -> str | None:
	"""A tag value trimmed and lowercased, or None when it is not a short safe string (AC-3)."""
	if not isinstance(value, str):
		return None
	value = value.strip(SPACE).lower()
	return value if TAG_VALUE.fullmatch(value) else None


def clean_first_seen(value, now: datetime) -> datetime | None:
	"""`first_seen` as a naive UTC datetime, or None unless it is a real UTC time no more than 1 day ahead of
	`now` (naive UTC) and no more than 120 days behind it (AC-3)."""
	if not isinstance(value, str):
		return None
	match = FIRST_SEEN.fullmatch(value)
	if not match:
		return None
	year, month, day, hour, minute, second, fraction = match.groups()
	try:
		moment = datetime(
			int(year),
			int(month),
			int(day),
			int(hour),
			int(minute),
			int(second),
			int((fraction or "0").ljust(3, "0")) * 1000,
		)
	except ValueError:
		return None
	return moment if now - MAX_AGE <= moment <= now + MAX_AHEAD else None


def clean(attribution, now: datetime | None = None) -> dict:
	"""The surviving tags and `first_seen` (naive UTC) from a dict or its JSON text; `{}` for anything else, or
	when no tag survives (AC-3, AC-5). Unknown keys are ignored. Never raises."""
	try:
		if isinstance(attribution, str):
			attribution = json.loads(attribution)
		if not isinstance(attribution, dict):
			return {}
		found = {tag: value for tag in TAGS if (value := clean_tag(attribution.get(tag)))}
		if not found:
			return {}
		first_seen = clean_first_seen(attribution.get("first_seen"), now or utc_now())
		if first_seen:
			found["first_seen"] = first_seen
		return found
	except Exception:
		return {}


def signup_fields(attribution) -> dict:
	"""The Books Signup fields for a `request_site` body's `attribution`, set once on insert (AC-5)."""
	found = clean(attribution)
	fields = {tag: found[tag] for tag in TAGS if tag in found}
	if "first_seen" in found:
		fields["utm_first_seen"] = found["first_seen"]
	return fields


def signup_properties(signup) -> dict:
	"""`signup_utm_*` and `signup_days_from_first_seen` for `site_requested`, empty fields left out (AC-6)."""
	try:
		props = {f"signup_{tag}": signup.get(tag) for tag in TAGS if signup.get(tag)}
		days = days_from_first_seen(signup)
		if days is not None:
			props["signup_days_from_first_seen"] = days
		return props
	except Exception:
		return {}


def days_from_first_seen(signup) -> int | None:
	"""Whole days from the first tagged visit to the sign up, rounded down and never below 0 (AC-6). Both are
	naive UTC: `requested_on` is set with `utc_now()` in the same insert that creates the row."""
	first_seen, requested_on = signup.get("utm_first_seen"), signup.get("requested_on")
	if not first_seen or not requested_on:
		return None
	return max(0, (get_datetime(requested_on) - get_datetime(first_seen)).days)


def site_signup(site: str):
	"""The Books Signup of a site: the Ready one first, else the newest; None when there is none. Raises on a
	failed read, so the caller can tell "no sign up" from "unknown" (AC-7)."""
	rows = frappe.get_all(
		SIGNUP,
		filters={"hosted_site": site},
		fields=["name", "status", "creation", "posthog_distinct_id", *TAGS],
	)
	if not rows:
		return None
	return max(rows, key=lambda row: (row.status == "Ready", get_datetime(row.creation)))


def acquisition(signup) -> dict:
	"""`acquisition_*` for a site's events from its Books Signup row (or None): the five tags the row has, or
	just `acquisition_source: "none"` when it has no `utm_source` (AC-7)."""
	if not signup or not signup.get("utm_source"):
		return {"acquisition_source": NONE}
	return {f"acquisition_{tag[4:]}": signup.get(tag) for tag in TAGS if signup.get(tag)}
