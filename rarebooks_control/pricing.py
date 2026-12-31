"""The one rule for what a hosted site pays (spec 0053 AC-3).

Books Plan holds the default prices and Books Hosted Site any price of its own. Nothing else reads a plan's
`amount` for a TZS site. The rule keys on currency, not on provider, so a later TZS provider uses the same prices.
"""

from decimal import ROUND_HALF_UP, Decimal

from rarebooks_control.rarebooks_control.doctype.books_plan.books_plan import CURRENCY_STEP

LOCAL_CURRENCY = "TZS"
LOCAL_PROVIDER = "Lipa Namba"
SITE_PRICE_FIELDS = {"Monthly": "monthly_price_tzs", "Yearly": "yearly_price_tzs"}


def price_for(row, plan) -> Decimal:
	"""What this Books Hosted Site row pays for one period of `plan`, rounded to the currency's unit.

	A test plan always uses its own amount and a USD plan always the plan's. A TZS plan uses the site's own
	price for that period when it is above 0.
	"""
	amount = plan.amount
	if plan.currency == LOCAL_CURRENCY and not plan.test_only:
		amount = row.get(SITE_PRICE_FIELDS[plan.billing_period]) or amount
	return Decimal(str(amount)).quantize(CURRENCY_STEP[plan.currency], rounding=ROUND_HALF_UP)


def tzs_prices(row) -> dict[str, Decimal]:
	"""The Lipa Namba prices this site is offered, by period, monthly first. A disabled plan is left out."""
	from rarebooks_control.api import plan_for

	plans = {period: plan_for(row, LOCAL_PROVIDER, period) for period in SITE_PRICE_FIELDS}
	return {period: price_for(row, plan) for period, plan in plans.items() if plan}
