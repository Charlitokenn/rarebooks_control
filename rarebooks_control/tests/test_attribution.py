"""Campaign attribution from the first tagged visit to the shop's events (spec 0037 AC-3, AC-5 to AC-8, AC-13)."""

import json
import os
from datetime import datetime
from unittest.mock import patch

import frappe

from rarebooks_control import analytics, attribution, onboarding
from rarebooks_control.tests.data_model import make_site
from rarebooks_control.tests.test_analytics import MARKETING_ID, NOW, SEND, AnalyticsTestCase, posthog_key
from rarebooks_control.tests.test_onboarding import ASK, OnboardingTestCase

CASES = os.path.join(os.path.dirname(__file__), "attribution-cases.json")
SIGNUP = "Books Signup"
TAGS = {
	"utm_source": "flyer",
	"utm_medium": "print",
	"utm_campaign": "rarebooks-offer",
	"utm_content": "back",
	"utm_term": "kariakoo",
}
SCAN = "2026-12-01T08:30:00.000Z"
KEEP = "Campaign source. Kept when the row is anonymized."


def iso(moment: datetime) -> str:
	"""The `Date.toISOString()` form the fixture compares in."""
	return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


class TestCleaningRule(AnalyticsTestCase):
	# covers: AC-3 (the Worker's attribution.ts is tested against the same file)
	def test_the_shared_cases(self):
		with open(CASES, encoding="utf-8") as cases:
			cases = json.load(cases)
		now = datetime.strptime(cases["now"], "%Y-%m-%dT%H:%M:%S.%fZ")
		for value, expected in cases["tags"]:
			with self.subTest(tag=value):
				self.assertEqual(attribution.clean_tag(value), expected)
		for text, expected in cases["attribution"]:
			with self.subTest(attribution=text):
				found = attribution.clean(text, now)
				if "first_seen" in found:
					found["first_seen"] = iso(found["first_seen"])
				self.assertEqual(found, expected or {})

	# covers: AC-3, AC-5
	def test_a_dict_and_its_json_text_clean_the_same(self):
		value = {**TAGS, "first_seen": SCAN, "gclid": "x"}
		self.assertEqual(attribution.clean(value, NOW), attribution.clean(json.dumps(value), NOW))
		self.assertEqual(attribution.clean(object(), NOW), {})


class TestRequestSite(OnboardingTestCase):
	def setUp(self):
		super().setUp()
		clock = patch("rarebooks_control.attribution.utc_now", return_value=datetime(2026, 12, 12, 10))
		clock.start()
		self.addCleanup(clock.stop)

	# covers: AC-5
	def test_the_tags_are_stored_on_insert(self):
		status, body = self.ask(onboarding.request_site, ASK, attribution={**TAGS, "first_seen": SCAN})
		self.assertEqual(status, 200, body)
		row = self.signup()
		self.assertEqual({tag: row.get(tag) for tag in TAGS}, TAGS)
		self.assertEqual(row.utm_first_seen, datetime(2026, 12, 1, 8, 30))

	# covers: AC-5
	def test_json_text_is_taken_too(self):
		self.ask(onboarding.request_site, ASK, attribution=json.dumps({"utm_source": "WhatsApp"}))
		self.assertEqual(self.signup().utm_source, "whatsapp")

	# covers: AC-3, AC-5, AC-13
	def test_a_hostile_or_broken_attribution_is_dropped_never_refused(self):
		for value in ({"utm_source": "<script>", "utm_term": "a" * 300}, "not json", [1], 42, None):
			with self.subTest(value=value):
				self._clear_signups()
				status, body = self.ask(onboarding.request_site, ASK, attribution=value)
				self.assertEqual(status, 200, body)
				row = self.signup()
				self.assertEqual([row.get(tag) for tag in (*TAGS, "utm_first_seen")], [None] * 6)

	# covers: AC-13 (with no PostHog key the source still reaches the desk, and nothing is sent)
	def test_with_no_posthog_key_the_tags_are_stored_and_no_event_is_queued(self):
		jobs = []
		real_enqueue = frappe.enqueue

		def record(method, **kwargs):
			jobs.append(method)
			if method != SEND:
				return real_enqueue(method, **kwargs)

		with (
			patch.dict(frappe.conf, {"posthog_project_key": ""}),
			patch("frappe.enqueue", side_effect=record),
		):
			status, body = self.ask(onboarding.request_site, ASK, attribution={**TAGS, "first_seen": SCAN})
		self.assertEqual(status, 200, body)
		row = self.signup()
		self.assertEqual({tag: row.get(tag) for tag in TAGS}, TAGS)
		self.assertEqual(row.utm_first_seen, datetime(2026, 12, 1, 8, 30))
		self.assertNotIn(SEND, jobs)

	# covers: AC-5
	def test_a_repeat_call_never_changes_the_first_tags(self):
		self.ask(onboarding.request_site, ASK, attribution={"utm_source": "flyer"})
		status, _body = self.ask(onboarding.request_site, ASK, attribution={"utm_source": "instagram"})
		self.assertEqual(status, 200)
		self.assertEqual(frappe.db.count(SIGNUP), 1)
		self.assertEqual(self.signup().utm_source, "flyer")

	# covers: AC-6
	def test_site_requested_carries_the_tags_and_the_days(self):
		with posthog_key():
			self.ask(onboarding.request_site, ASK, attribution={**TAGS, "first_seen": SCAN})
		[(_method, kwargs)] = [job for job in self.jobs if job[0] == SEND]
		[event] = kwargs["batch"]
		row = self.signup()
		self.assertEqual(
			event["properties"],
			{
				**{f"signup_{tag}": value for tag, value in TAGS.items()},
				"signup_days_from_first_seen": (row.requested_on - datetime(2026, 12, 1, 8, 30)).days,
			},
		)

	# covers: AC-6
	def test_no_tags_sends_no_tag_properties(self):
		with posthog_key():
			self.ask(onboarding.request_site, ASK)
		[(_method, kwargs)] = [job for job in self.jobs if job[0] == SEND]
		self.assertEqual(kwargs["batch"][0]["properties"], {})


class TestDays(AnalyticsTestCase):
	# covers: AC-6
	def test_whole_days_rounded_down_never_below_zero(self):
		cases = [
			(datetime(2026, 11, 28, 11, 0), 0),
			(datetime(2026, 11, 28, 12, 30), 0),
			(datetime(2026, 11, 27, 12, 0, 0, 123001), 0),
			(datetime(2026, 11, 27, 12, 0, 0, 123000), 1),
			(datetime(2026, 11, 1), 27),
		]
		for first_seen, days in cases:
			with self.subTest(first_seen=first_seen):
				row = frappe._dict(utm_first_seen=first_seen, requested_on=NOW)
				self.assertEqual(attribution.days_from_first_seen(row), days)
		self.assertIsNone(attribution.days_from_first_seen(frappe._dict(requested_on=NOW)))

	# covers: AC-6
	def test_a_same_day_sign_up_sends_zero(self):
		row = self.signup(utm_source="flyer", utm_first_seen=datetime(2026, 11, 28, 9))
		self.assertEqual(
			attribution.signup_properties(row),
			{"signup_utm_source": "flyer", "signup_days_from_first_seen": 0},
		)


class TestSiteEvents(AnalyticsTestCase):
	def site_ready(self, site="asha.rarebooks.cc") -> dict:
		analytics.queue_event("site_ready", site=site, moment=NOW)
		return self.only("site_ready")

	# covers: AC-7
	def test_every_site_event_carries_the_campaign_next_to_site_key(self):
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		self.signup(hosted_site=row.name, posthog_distinct_id=MARKETING_ID, **TAGS)
		event, group = self.site_ready(row.name)
		self.assertEqual(
			event["properties"],
			{
				"$groups": {"site": row.name},
				"site_key": row.name,
				**{f"acquisition_{tag[4:]}": value for tag, value in TAGS.items()},
			},
		)
		self.assertEqual(event["distinct_id"], MARKETING_ID)
		# Group analytics is not bought: the group's properties stay as spec 0027 set them.
		self.assertFalse([key for key in group["properties"]["$group_set"] if key.startswith("acquisition")])

	# covers: AC-7
	def test_a_site_with_no_source_says_none(self):
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		self.signup(hosted_site=row.name, utm_medium="print")
		event, _group = self.site_ready(row.name)
		self.assertEqual(event["properties"]["acquisition_source"], "none")
		self.assertFalse({"acquisition_medium"} & set(event["properties"]))

	# covers: AC-7, AC-13
	def test_a_failed_lookup_sends_the_event_without_any_campaign(self):
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		with patch("rarebooks_control.attribution.site_signup", side_effect=RuntimeError):
			event, _group = self.site_ready(row.name)
		self.assertFalse([key for key in event["properties"] if key.startswith("acquisition")])
		self.assertEqual(event["distinct_id"], f"site:{row.name}")

	# covers: AC-7
	def test_the_ready_sign_up_wins_else_the_newest(self):
		row = make_site("asha.rarebooks.cc", time_zone="UTC")
		self.assertIsNone(attribution.site_signup(row.name))
		self.signup(hosted_site=row.name, utm_source="flyer")
		self.assertEqual(attribution.site_signup(row.name).utm_source, "flyer")
		# `hosted_site` is unique today, so the order is checked on rows as `get_all` would return them.
		ready = frappe._dict(status="Ready", creation=datetime(2026, 11, 1), utm_source="flyer")
		newer = frappe._dict(status="Released", creation=datetime(2026, 12, 1), utm_source="partner")
		with patch("frappe.get_all", return_value=[newer, ready]):
			self.assertEqual(attribution.site_signup(row.name).utm_source, "flyer")
		with patch("frappe.get_all", return_value=[frappe._dict(ready, status="Failed"), newer]):
			self.assertEqual(attribution.site_signup(row.name).utm_source, "partner")


class TestSchema(AnalyticsTestCase):
	# covers: AC-5, AC-8
	def test_the_six_fields_are_read_only_kept_on_anonymization_and_two_are_filters(self):
		meta = frappe.get_meta(SIGNUP)
		for field in (*TAGS, "utm_first_seen"):
			with self.subTest(field=field):
				df = meta.get_field(field)
				self.assertTrue(df.read_only)
				self.assertEqual(df.description, KEEP)
		self.assertEqual(
			{field for field in TAGS if meta.get_field(field).in_standard_filter},
			{"utm_source", "utm_campaign"},
		)
		self.assertTrue(meta.get_field("section_break_source").collapsible)
