"""Requests that were waiting on their domain become Ready now (spec 0038 AC-5).

Before spec 0038 a sign up turned Ready only at the Primary step. Every Books Signup still Preparing with step
Domain has its owner already, so it goes through the same `mark_ready` as the Owner step: `ready_on` now, the
Ready notice started (so its owner gets the Ready email) and `site_ready` queued. One row lock and one commit per
row; a second run finds nothing to change. Requests already Failed on a domain cause are left to Retry or Release.
"""

import frappe

from rarebooks_control.onboarding import SIGNUP, mark_ready


def execute():
	for name in frappe.get_all(SIGNUP, filters={"status": "Preparing", "step": "Domain"}, pluck="name"):
		row = frappe.get_doc(SIGNUP, name, for_update=True)
		if row.status == "Preparing" and row.step == "Domain":
			mark_ready(row)
		frappe.db.commit()
