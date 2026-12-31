# Rarebooks Control

The RareBooks billing control site: a Frappe app holding the hosted site registry, plans, checkouts, payment events and the pushes to hosted sites.

## Stack

- **Language / Runtime**: Python 3.14 (`requires-python = ">=3.14"`)
- **Framework**: Frappe version 16 (`frappe >=16.36.0,<17.0.0`), installed and managed by bench, not pip
- **Key dependencies**: MariaDB 11.8, Redis (cache and queue), `requests` (comes with Frappe); payments by M-Pesa Lipa Namba (TZS, confirmed by hand in desk) and PayPal (USD)
- **Package manager**: bench (`frappe-bench` via `uv tool install`); build backend flit_core

## Build approach

Tracer Bullet: each slice is built end to end and works before the next starts. Source: the scope file in the sibling `rarebooks-web` repo (`docs/scope/scope.md`, feature 8).

## Commands

```bash
# Install (from your bench folder)
bench get-app --soft-link <path-to-this-repo>
bench --site <site> install-app rarebooks_control
bench --site <site> migrate

# Lint and format check (same version as CI and pre-commit)
uvx ruff@0.14.10 check rarebooks_control
uvx ruff@0.14.10 format --check rarebooks_control

# PayPal go live check, read only (before and after paypal_mode changes; spec 0008 task 20)
bench --site <site> execute rarebooks_control.paypal_check.run

# Test (the site needs allow_tests set to 1)
bench --site <site> run-tests --app rarebooks_control

# Desk UI tests (Playwright, `playwright/tests/`; the site must be served with `bench start` and allow tests)
bench --site <site> run-ui-tests rarebooks_control --headless
```

There is no build step and no `package.json`; run everything through bench inside a bench folder.

## Specs

Specs are referenced by number in commits, comments and tests (for example spec 0008, AC-14), but they are not stored in this repo. The pre-commit config points to the sibling `rarebooks-web` repo, which likely holds them.

## Rules

- Tabs for Python and JS indentation, double quotes, line length 110 (ruff config in `pyproject.toml`). Keep the ruff version (`0.14.10`) the same in `.github/workflows/ci.yml`, `.pre-commit-config.yaml` and the `rarebooks-web` repo.
- Every whitelisted method must carry type annotations; `hooks.py` sets `require_type_annotated_api_methods = True`, so Frappe refuses an unannotated one.
- Wrap every user facing message in `_()` for translation; raise errors with `frappe.throw`.
- Comments explain why and cite the spec and acceptance criterion they come from (`spec 0008 AC-1`). Tests mark what they prove with `# covers: AC-n`.
- Money is a `Decimal` rounded with `ROUND_HALF_UP` to the currency's smallest unit (whole TZS, USD cents), never a float.
- Schema changes go through `bench migrate`; data fixes go in `rarebooks_control/patches/` and are listed in `patches.txt`.
- Signed endpoints (`api.py`, `webhooks.py`) answer through `signing.signed_response`, never `frappe.throw` or Frappe's `message` wrapper, so the bytes signed are the bytes sent (spec 0008 AC-5).
- `tests/signing_vectors.json` must stay byte for byte identical to `frappe_books/tests/signing_vectors.json` in `rarebooks-web` and `tests/onboarding/signing_vectors.json` in `rarebooks-site`. Change all three together.
- `tests/email_key_cases.json` must stay byte for byte identical to `tests/onboarding/email_key_cases.json` in `rarebooks-site`: `onboarding.email_key` and the Worker's `emailKey` follow one rule (spec 0014 AC-9). Change both together.
- `tests/attribution-cases.json` must stay byte for byte identical to `tests/onboarding/attribution-cases.json` in `rarebooks-site`: `attribution.clean` and the Worker's `src/lib/attribution.ts` follow one cleaning rule for campaign tags (spec 0037 AC-3). Change both together.
- The four guest endpoints in `onboarding.py` (`check_subdomain`, `request_site`, `signup_status`, `owner_link`) are called only by the `rarebooks-site` Worker, signed with Books Onboarding Settings `marketing_secret`, never a site's `control_secret` (spec 0014 AC-8).
- Email the operator through `alerts.send_ops`, never `frappe.sendmail(now=True)`: Frappe sends that after the commit with no guard, so an SMTP outage turns a saved change into HTTP 500 and a signed endpoint loses its answer.
- Every payment change goes through `billing.confirm_*`: lock the site row, ask PayPal or check the Lipa Namba record, then write. A webhook body alone never changes billing (spec 0008 AC-9). A payment by the period, from any provider, is applied by `billing.apply_paid_period` (spec 0053).
- Only `pricing.price_for` works out what a site pays: its own `monthly_price_tzs` or `yearly_price_tzs`, else the Books Plan `amount`. Never read a plan's `amount` for a TZS site anywhere else (spec 0053 AC-3).
- `state.GRACE_DAYS` and `state.RENEW_NOTICE_DAYS` have a copy in `rarebooks-web` (`frappe_books/subscription/clock.py`), and a test in each repo pins them. Change both together (spec 0053 AC-13).
- Only `providers/frappe_cloud.py` talks to Frappe Cloud, at `https://cloud.frappe.io` with no redirect followed (an archive must never be sent twice, spec 0011 AC-1); tests patch every public function (`get_site`, `update_config`, `archive`, the domain methods of spec 0012 and `new_site` for the warm pool, spec 0014 AC-15). Its key, secret and team come from site config (`frappe_cloud_api_key`, `frappe_cloud_api_secret`, `frappe_cloud_team`), act on every site of the team, and are never logged.
- Frappe Cloud's `update_config` replaces a site's whole config with the list it is given, so `frappe_cloud.update_config` reads the Site Config rows (`press.api.client.get_list`) and sends the merged list; a Password row goes back as its `*******` mask, which press keeps as stored. A failed read writes nothing (spec 0010 AC-11).
- A 403 from Frappe Cloud's `get` never proves an archive by itself, since a wrong or revoked key answers the same; it counts only for a drop we started, together with `domain_exists` showing the site's name released (`removal.site_archived`, spec 0013 AC-1).
- Only `providers/posthog.py` talks to PostHog, through the capture v1 endpoint (not `/batch/`, which answers 200 and drops bad events); tests patch `send`. Its key comes from site config (`posthog_project_key`) and is never logged; with no key nothing is sent (spec 0027 AC-12, AC-19).
- Lifecycle events go through `analytics.queue_event`, built in the caller's transaction and sent by a job after commit, so a rolled back write sends nothing; a PostHog failure is logged once, never raised or retried, and never touches billing, a signed answer or an email. No email or person's or company name is sent; the shop id is the site's public address (spec 0027 AC-13).
- Campaign tags (spec 0037) are cleaned by `attribution.clean`, set on Books Signup only in `request_site`'s insert and never written after. Every site event carries `acquisition_*` from the same Books Signup row as its `distinct_id` (`attribution.site_signup`, Ready first, else newest); group analytics is not bought, so nothing campaign related goes in `$group_set`.
- Only `providers/cloudflare.py` talks to Cloudflare (DNS records on one zone, spec 0012 AC-13); tests patch `find_records`, `create_cname` and `delete_record`. Its token, zone id and parent domain come from site config (`cloudflare_api_token`, `cloudflare_zone_id`, `books_site_domain`) and are never logged.

## Agent skills

No Agent Skills found for this stack yet (searched November 2026).

MCP servers: paypal/paypal-mcp-server (recommended), Sena-IT/frappe-mcp-server (recommended, community)

## Context files

- [rarebooks_control/rarebooks_control/doctype/AGENTS.md](rarebooks_control/rarebooks_control/doctype/AGENTS.md): the billing DocTypes, their permissions, secrets and test helpers

_Drafted by /audit from the repo, worth a quick human pass. Edit freely: once a line stops matching this draft, later runs treat it as curated and will flag rather than overwrite it._
