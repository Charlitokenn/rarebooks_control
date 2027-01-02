"""Pushing a site's state to its customer site (spec 0008 AC-13)."""

from unittest.mock import patch

import frappe
import requests
from frappe.tests import IntegrationTestCase

from rarebooks_control import push
from rarebooks_control.tests.control import CustomerStub, reset_billing
from rarebooks_control.tests.data_model import make_site

SITE = "Books Hosted Site"


class IntegrationTestPush(IntegrationTestCase):
	def setUp(self):
		reset_billing()

	def test_a_failed_push_is_failing_with_the_next_try_due(self):
		# covers: AC-13
		row = make_site("down.push.example.com", state_version=1, push_status="Pending")
		stub = CustomerStub(row.get_password("control_secret"), error=requests.Timeout())
		with patch("rarebooks_control.push.post", stub):
			push.push_site(row.name)
		row.reload()
		self.assertEqual((row.push_status, row.push_attempts, row.pushed_version), ("Failing", 1, 0))
		self.assertEqual(row.last_push_error, "push failed: Timeout")
		self.assertEqual(round((row.next_push_on - row.failing_since).total_seconds() / 60), 1)
		self.assertEqual([push.retry_minutes(n) for n in range(1, 7)], [1, 5, 15, 60, 60, 60])

	def test_a_change_during_a_push_sends_again(self):
		# covers: AC-13 (`pushed_version` must reach `state_version` before the row is Synced)
		row = make_site("busy.push.example.com", state_version=2, push_status="Pending")

		def change_meanwhile(*args, **kwargs):
			frappe.db.set_value(SITE, row.name, "state_version", 3)
			return stub(*args, **kwargs)

		stub = CustomerStub(row.get_password("control_secret"), result="ignored")
		with (
			patch("rarebooks_control.push.post", change_meanwhile),
			patch("rarebooks_control.push.queue_push") as queue_push,
		):
			push.push_site(row.name)
		row.reload()
		self.assertEqual((row.pushed_version, row.push_status), (2, "Pending"))
		queue_push.assert_called_once_with(row.name)

	def test_a_removed_site_is_never_pushed(self):
		# covers: AC-13
		row = make_site("removed.push.example.com", status="Removed", state_version=1)
		with patch("rarebooks_control.push.post") as post:
			push.push_site(row.name)
		post.assert_not_called()
