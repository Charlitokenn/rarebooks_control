"""Emails to a Tanzanian shop's owner before and after its payment runs out (spec 0053 AC-14).

Lipa Namba never renews on its own, so the owner hears when the renew notice starts and on the day after
`paid_until`. Each email goes at most once per `paid_until`: the site row keeps the `paid_until` each one was last
sent for. A run missed on the day is made up while the site is still in the same phase.
"""

from datetime import datetime, timedelta

import frappe
from frappe import _
from frappe.utils import escape_html, getdate

from rarebooks_control.billing import LIPA_PROVIDER, payment_waiting, receipt_language
from rarebooks_control.pricing import LOCAL_CURRENCY, tzs_prices
from rarebooks_control.removal_mail import SUBSCRIPTION_PATH, long_date
from rarebooks_control.signing import utc_now
from rarebooks_control.state import GRACE_DAYS, LOCAL_ZONE, RENEW_NOTICE_DAYS, site_moment

SITE = "Books Hosted Site"
SETTINGS = "Books Lipa Namba Settings"
SEND_FROM_HOUR = 8
NOTICE, ENDED = "renew_email_for", "ended_email_for"


def hourly():
	"""One locked read, one email at most and one commit per site. A site that fails is logged and skipped."""
	if not frappe.db.get_single_value(SETTINGS, "send_reminders"):
		return
	sites = frappe.get_all(
		SITE,
		filters={
			"status": "Active",
			"provider": LIPA_PROVIDER,
			"exempt": 0,
			"paid_until": ("is", "set"),
		},
		pluck="name",
	)
	# Each site then reads its own row past this list's snapshot.
	frappe.db.commit()
	for site in sites:
		try:
			remind(site, utc_now())
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(f"Lipa Namba reminder failed for {site}")
			frappe.db.commit()


def remind(site: str, now: datetime):
	"""Send the email this site is due now, if any. The marker is set only once the email is queued."""
	row = frappe.get_doc(SITE, site, for_update=True)
	if row.status != "Active" or row.provider != LIPA_PROVIDER or row.exempt or not row.owner_email:
		return
	due = due_email(row, now)
	if not due or payment_waiting(site):
		return
	send(row, due)
	frappe.db.set_value(SITE, site, due, getdate(row.paid_until), update_modified=False)


def due_email(row, now: datetime) -> str | None:
	"""The marker field of the email to send at `now` (naive UTC), or None. The days are those of the customer
	clock: `renew_soon` up to and including `paid_until`, then grace."""
	if not row.paid_until:
		return None
	local = site_moment(now, row.time_zone or LOCAL_ZONE)
	if local.hour < SEND_FROM_HOUR:
		return None
	paid_until = getdate(row.paid_until)
	days_left = (paid_until - local.date()).days
	if days_left >= 0:
		# A site set to renew on its own has no renew notice.
		in_notice = days_left <= RENEW_NOTICE_DAYS.get(row.billing_period, RENEW_NOTICE_DAYS["Yearly"])
		marker = NOTICE if in_notice and not row.auto_renews else None
	else:
		marker = ENDED if -days_left <= GRACE_DAYS else None
	if not marker or (row.get(marker) and getdate(row.get(marker)) == paid_until):
		return None
	return marker


def send(row, marker: str):
	lang = receipt_language(row.language)
	company = row.company_name or row.site
	ends = long_date(row.paid_until, lang)
	if marker == NOTICE:
		subject = _("Your RareBooks payment runs out on {0}", lang=lang).format(ends)
		opening = _(
			"The payment for {0} runs out on {1}. Nothing renews on its own, so pay again to keep working.",
			lang=lang,
		).format(company, ends)
	else:
		subject = _("Your RareBooks payment has run out", lang=lang)
		opening = _(
			"The payment for {0} ran out on {1}. You can keep working until {2}. After that your books are read only until you pay.",
			lang=lang,
		).format(company, ends, long_date(getdate(row.paid_until) + timedelta(days=GRACE_DAYS), lang))
	lines = [
		opening,
		*price_lines(row, lang),
		_("See the number and how to pay: {0}", lang=lang).format(
			row.site_url.rstrip("/") + SUBSCRIPTION_PATH
		),
		_("Already paid? Send us your M-Pesa message and we will confirm it.", lang=lang),
	]
	frappe.sendmail(
		recipients=[row.owner_email],
		subject=subject,
		message="<br>".join(escape_html(line) for line in lines),
		reference_doctype=SITE,
		reference_name=row.name,
	)


def price_lines(row, lang: str) -> list[str]:
	"""A line for each plan on offer at this site's price. None on offer, no lines at all."""
	labels = {"Monthly": _("Monthly: {0}", lang=lang), "Yearly": _("Yearly: {0}", lang=lang)}
	lines = [
		labels[period].format(f"{LOCAL_CURRENCY} {price:,.0f}") for period, price in tzs_prices(row).items()
	]
	return [_("Pay by M-Pesa Lipa Namba:", lang=lang), *lines] if lines else []
