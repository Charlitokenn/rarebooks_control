"""PostHog, the only place the control site talks to PostHog (spec 0027 AC-12).

One function, `send`, posts one batch to PostHog's capture v1 endpoint. Capture v1, not the legacy `/batch/`,
because it answers per event and refuses a malformed request, where `/batch/` answers 200 and drops events
silently. The project key comes from the control site's `site_config.json` (`posthog_project_key`). It is public
by design, but it is still never logged, and neither is a request body. Tests patch `send`.
"""

import logging
import uuid

import frappe
import requests

import rarebooks_control
from rarebooks_control.signing import utc_now

CAPTURE_URL = "https://eu.i.posthog.com/i/v1/analytics/events"
TIMEOUT_SECONDS = 10
# Per event results that mean the event was not stored as sent (AC-12).
FAILED_RESULTS = ("drop", "warning", "retry")
# Capture v1 refuses a request without these with 400 `missing_required_headers` (spec 0027 AC-12).
SDK_INFO = f"rarebooks-control/{rarebooks_control.__version__}"
# A send is never retried (AC-13), so every request is its first attempt.
FIRST_ATTEMPT = "1"


def is_configured() -> bool:
	key = frappe.conf.get("posthog_project_key")
	return isinstance(key, str) and bool(key.strip())


def send(events: list[dict]):
	"""Post the batch; with no key, send nothing. A failure logs one line and is never raised or retried (AC-13)."""
	if not events or not is_configured():
		return
	now = rfc3339(utc_now())
	body = {"created_at": now, "batch": events}
	try:
		response = requests.post(
			CAPTURE_URL,
			json=body,
			headers=request_headers(frappe.conf.posthog_project_key.strip(), now),
			timeout=TIMEOUT_SECONDS,
			allow_redirects=False,
		)
	except requests.RequestException as error:
		_log_failure(events, f"failed: {type(error).__name__}")
		return
	if response.status_code != 200:
		_log_failure(events, f"answered HTTP {response.status_code}")
		return
	failed = _failed_results(response)
	if failed:
		_log_failure(events, f"refused events: {', '.join(failed)}")


def request_headers(key: str, now: str) -> dict:
	"""The key and the four headers capture v1 requires. The timestamp lets PostHog correct a wrong clock."""
	return {
		"Authorization": f"Bearer {key}",
		"PostHog-Sdk-Info": SDK_INFO,
		"PostHog-Attempt": FIRST_ATTEMPT,
		"PostHog-Request-Id": str(uuid.uuid4()),
		"PostHog-Request-Timestamp": now,
	}


def analytics_logger() -> logging.Logger:
	"""The analytics log, at WARNING at least. Frappe sets its loggers to ERROR in production, which would drop
	the one line a failed send writes (AC-13); `removal.removal_logger` does the same for its INFO lines."""
	logger = frappe.logger("rarebooks_control.analytics")
	if not logger.isEnabledFor(logging.WARNING):
		logger.setLevel(logging.WARNING)
	return logger


def rfc3339(moment) -> str:
	"""A naive UTC moment as `2026-11-28T12:00:00.000Z`: capture v1 wants millisecond precision."""
	return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _failed_results(response) -> list[str]:
	"""`result detail` for each event PostHog did not store as sent; its answer is `{results: {uuid: {...}}}`."""
	try:
		results = (response.json() or {}).get("results") or {}
	except (ValueError, AttributeError):
		return ["an unreadable answer"]
	failed = []
	for outcome in results.values():
		if not isinstance(outcome, dict) or outcome.get("result") in FAILED_RESULTS:
			result = outcome.get("result") if isinstance(outcome, dict) else "unknown"
			detail = outcome.get("detail") or outcome.get("details") if isinstance(outcome, dict) else None
			failed.append(f"{result} {detail}" if detail else str(result))
	return failed


def _log_failure(events: list[dict], what: str):
	# Event names only: never the key, never the body (AC-13).
	names = ", ".join(sorted({event.get("event", "?") for event in events}))
	analytics_logger().warning(f"PostHog send of {names} {what}")
