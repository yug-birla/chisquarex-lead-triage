# Problem statement acceptance matrix

Source: `CSX WI '26 PS.pdf` (Messy Lead Intake & Triage Pipeline), re-read 2026-12-03 for M15.2.

Two kinds of evidence are kept apart:
- **Impl**: automated tests or local end-to-end runs (local PostgreSQL, live Gemini/DNS/HTTP
  where stated). This proves the code, not the deployment.
- **Live**: checks against the public deployment. **None has run yet**, because M15.x is not
  deployed. Every live row is `BLOCKED (deploy)` until it has actually run.

Status values: `MET (impl)`, `BLOCKED (deploy)`, `GAP`, `PASS (live)` (none yet).

## §1 Context and objective

| Requirement | Impl | Live |
|---|---|---|
| Standalone pipeline: messy input → LLM extraction → live enrichment → deterministic triage → review → outbound webhook | MET (impl): full backend suite, local live runs M8–M13 (DEPLOYMENT_LOG) | BLOCKED (deploy) |

## §2.1 Multi-channel ingestion

| Requirement | Impl | Live |
|---|---|---|
| Single-lead form: paste text, choose source (email/form/dm/transcript) | MET (impl): `LeadIntakePage.jsx`; public at `/intake` with no sign-in | BLOCKED (deploy) |
| 2–3 clickable sample presets | MET (impl): 3 presets (Logistics startup, Clinic inquiry, Spam message), `LeadIntakePage.test.jsx` | BLOCKED (deploy) |
| CSV upload (`source`, `raw_text`, optional `external_id`) | MET (impl): `BulkUpload.jsx`, `POST /api/batches`; anonymous upload in `test_public_evaluation.py` | BLOCKED (deploy) |
| Header validation; controlled concurrency + rate limiting | MET (impl): `csv_batch.py` (CSV_MISSING_HEADERS, CSV_DUPLICATE_HEADERS, ≤ 200 rows), worker concurrency 4, LLM token buckets, 5 uploads/10 min/IP | BLOCKED (deploy) |
| Batch progress / per-row status; malformed rows isolated | MET (impl): SSE stream (anonymous stream tickets), per-row INVALID_* (M10 local run: 3 invalid + 3 completed in one file) | BLOCKED (deploy) |
| Public `POST /api/ingest` without auth | MET (impl): public principal; `test_anonymous_ingest_succeeds…`; local run 201 | BLOCKED (deploy): needs `PUBLIC_EVALUATION_MODE=true` on Render |
| 400 JSON error if `raw_text` missing / empty / not a string | MET (impl): `domain/intake.py`, `test_ingest.py` | BLOCKED (deploy) |
| Response `lead_id, status, extracted, enrichment, routing_reason` with 200/201 | MET (impl): new lead 201, duplicate 200, **both in the full PS shape** for anonymous and signed-in callers (M15.2). Website ingest keys stay acknowledgement-only by design. Tests: `test_anonymous_duplicate_returns_the_evaluation_lead_in_the_ps_contract`, `test_anonymous_duplicate_cannot_retrieve_legacy_or_customer_leads`, `test_customer_duplicates_stay_inside_the_customer_workspace`, `test_ingest_key_duplicates_stay_acknowledgement_only` | BLOCKED (deploy) |

## §2.2 LLM extraction and validation

| Requirement | Impl | Live |
|---|---|---|
| Free-tier LLM extracts `extracted` | MET (impl): Gemini `gemini-3.5-flash-lite` → Groq; live local runs M8/M9/M10 | BLOCKED (deploy) |
| Strict validation; malformed JSON → retry or safe fallback to NEEDS_REVIEW | MET (impl): Pydantic + normalisation, 1 repair attempt per provider, FALLBACK → NEEDS_REVIEW (`test_llm_gateway.py`, `test_extraction.py`) | BLOCKED (deploy) |
| Missing values `null` and listed in `missing_fields` | MET (impl): `test_extraction.py` | BLOCKED (deploy) |

## §2.3 Live enrichment

| Requirement | Impl | Live |
|---|---|---|
| Live DNS/MX check; free-provider flag | MET (impl): `email_domain.py`, `free_email.py`; live local runs (real MX for northstar/acme cases) | BLOCKED (deploy) |
| Live HTTP website check with a strict timeout; status code + `<title>` | MET (impl): `website.py` through the Secure HTTP Client (bounded total timeout, SSRF-safe); live local run HTTP 200 + title | BLOCKED (deploy) |
| Failures logged in `enrichment_errors`, pipeline completes | MET (impl): dead Acme/FreightPulse domains → NEEDS_REVIEW with errors (M8 local run) | BLOCKED (deploy) |

## §2.4 Deterministic triage and review

| Requirement | Impl | Live |
|---|---|---|
| REJECTED: SPAM / gibberish / no actionable request | MET (impl): `triage/engine.py`, `test_triage.py` | BLOCKED (deploy) |
| AUTO_QUALIFIED: SALES/PARTNERSHIP, confidence ≥ 0.75, contact present, valid non-free email **or** live website | MET (impl): `AUTO_QUALIFY_CONFIDENCE = 0.75`, `test_triage.py` | BLOCKED (deploy) |
| NEEDS_REVIEW: everything else (low confidence, missing contact, free email, SUPPORT, failed lookups) | MET (impl): `test_triage.py` | BLOCKED (deploy) |
| The LLM never sets the final status | MET (impl): status computed only in `triage/engine.py` | n/a |
| Filterable dashboard: All, Auto-qualified, Needs review, Approved, Rejected | MET (impl): `LeadManagementPage.jsx`, tests | BLOCKED (deploy) |
| Review: inspect raw text, edit fields, Approve (→ APPROVED + webhook) / Reject | MET (impl): `ReviewEditor.jsx`, `test_review.py`; anonymous approve in the evaluation workspace tested | BLOCKED (deploy) |

## §2.5 Webhook, persistence, trace

| Requirement | Impl | Live |
|---|---|---|
| Settings input for any destination (webhook.site, Discord, Slack) | MET (impl): `WebhookSettings.jsx`, editable in the public evaluation workspace; SSRF validation on save and delivery | BLOCKED (deploy) |
| Auto POST on AUTO_QUALIFIED or APPROVED | MET (impl): delivery service + worker, Discord/Slack adapters, `test_webhooks.py` against a local receiver | BLOCKED (deploy): **external delivery never verified**; local runs kept delivery disabled |
| Failed deliveries logged; manual Retry Webhook button | MET (impl): `webhook_attempts`, retry endpoint + button, tests | BLOCKED (deploy) |
| Trace: raw input, extracted JSON, enrichment codes/errors, routing reason, timestamps, webhook status | MET (impl): `GET /api/leads/{id}/trace`, `Timeline.jsx`, `test_leads_api.py` | BLOCKED (deploy) |
| Real database; data persists across refreshes | MET (impl): PostgreSQL. Production Supabase migrated 0001–0004, evaluation workspace provisioned, verified as `app_runtime` (2026-12-03) | BLOCKED (deploy) for the app round-trip |
| Export to CSV of the active filtered view | MET (impl): `ExportButton`, `GET /api/leads/export`, `test_export_csv.py` | BLOCKED (deploy) |

## §3 Open access (no login screen)

| Requirement | Impl | Live |
|---|---|---|
| No signup or login screen | MET (impl) for the **evaluation build** (`VITE_APP_MODE=evaluation`): no auth routes, no sign-in links, and the auth screens and Supabase client are not in the bundle (verified by build-output inspection). `/login`, `/signup`, `/forgot-password`, `/reset-password`, `/app` fall back to the dashboard (`App.test.jsx`). The SaaS build with auth is a separate configuration and is not the evaluation deployment. | BLOCKED (deploy): the Pages project must be built with `VITE_APP_MODE=evaluation` |
| Live URL lands directly on the dashboard | MET (impl): `/` renders the dashboard signed out | BLOCKED (deploy) |
| `POST /api/ingest` without cookies or login | MET (impl) | BLOCKED (deploy) |

## §4 Engineering ownership — DECISIONS.md

| Requirement | Impl | Live |
|---|---|---|
| `DECISIONS.md`, max 1 page: architecture, CSV concurrency/rate limits, dedup, LLM reliability, API security, a real bug fixed, next 2 weeks | MET: `DECISIONS.md` (repo root, 654 words, about one page). Every claim checked against code (`MAX_DATA_ROWS = 200`, rpm settings, gateway docstring, Secure HTTP Client, DEBUG_LOG deadlock entry) | n/a |

## §5 Non-functional and deployment

| Requirement | Impl | Live |
|---|---|---|
| Frontend and backend publicly reachable | n/a | BLOCKED (deploy) |
| Free tier only | MET (design): Supabase free, Render free web service, Cloudflare Pages, GitHub Actions worker, Gemini/Groq free tiers | BLOCKED (deploy): confirm Render's free plan is used (PC-01) |
| No secrets in the frontend bundle; `.env` not committed | MET (impl): built bundles contain no service-role key, DB URL or LLM key; `.env` git-ignored. The evaluation bundle contains no Supabase values at all. | BLOCKED (deploy): recheck the deployed bundle |
| Incremental git history | MET: progressive commits since 2026-12-02 | BLOCKED until pushed |

## §6 Sample inputs

| Sample | Impl evidence | Live |
|---|---|---|
| Sample 1 (FreightPulse, messy legitimate) | Local live run: extracted correctly; NEEDS_REVIEW because `freightpulse.com` was not resolvable/live then (enrichment errors recorded) | BLOCKED (deploy) |
| Sample 2 (clinic, gmail) | NEEDS_REVIEW (free email), local live run | BLOCKED (deploy) |
| CSV: Northstar / spam / billing bug | AUTO_QUALIFIED / REJECTED / NEEDS_REVIEW, M10 local run | BLOCKED (deploy) |

## §7 Submission checklist

| Item | Status |
|---|---|
| Live application URL, open without login | BLOCKED (deploy) |
| Public GitHub repo, incremental history, README with a working `curl` for the live `POST /api/ingest` | **GAP until deploy**: README still says the live URL and curl will be added after deployment; local commits not pushed |
| DECISIONS.md | MET |

## Production database state (verified 2026-12-03)

- Supabase `neqtxoeigylzluzghqci`, session pooler :5432, client TLS.
- Ledger 0001–0004 with checksums matching the repository.
- One workspace: `3e5ad84d-cfa9-4251-9097-b66b1e9f0a6a`, kind `evaluation`, 0 members, 0 leads.
  No legacy workspace, no customer data.
- 45 checks run logged in as `app_runtime`, all rolled back, all PASS (see DEPLOYMENT_LOG).
