# ChiSquareX — Messy Lead Intake & Triage Pipeline

A pipeline that turns unstructured inbound business inquiries (emails, form posts, DMs, call
transcripts) into structured, verified and deterministically routed leads. It:

- accepts **single leads** (web form or public API) and **bulk CSV uploads**;
- **extracts** structured fields with an LLM and validates them against a strict schema;
- **enriches** each lead with live DNS/MX and website checks;
- **routes** leads with deterministic rules in code (the LLM never sets the final status);
- supports **human review**, field edits and approval, with full version history;
- sends **outbound webhooks** (generic, Discord, Slack) with retries;
- keeps an **execution trace** per lead and exports the filtered view to **CSV**.

Built for the ChiSquareX Winter Internship 2026 problem statement ("Messy Lead Intake & Triage
Pipeline").

## Live deployment

| | URL |
|---|---|
| Evaluation application | https://chisquarex-evaluation.pages.dev/ |
| API base URL | https://chisquarex-api.onrender.com |
| Ingestion endpoint | `POST https://chisquarex-api.onrender.com/api/ingest` |
| API docs (OpenAPI) | https://chisquarex-api.onrender.com/api/docs |
| Source code | https://github.com/yug-birla/chisquarex-lead-triage |

The evaluation application opens **without login** straight onto the dashboard. Every visitor
shares one workspace of synthetic data.

> ⚠️ **Do not enter real customer data or other sensitive information.** Anything submitted to
> the evaluation workspace is visible to every other visitor.

> ⏱️ **Cold start:** the API runs on Render's free tier, which sleeps after inactivity. The first
> request after a quiet period can take **about 60 seconds** while the instance wakes. Later
> requests are fast. Continuous uptime is not guaranteed.

## Try the API

`POST /api/ingest` needs no login, cookie or API key for the public evaluation workspace.

Request body (JSON):

| Field | Required | Notes |
|---|---|---|
| `source` | yes | One of `email`, `form`, `dm`, `transcript` |
| `raw_text` | yes | Non-empty string, max 10 000 characters |
| `external_id` | no | Optional source-scoped ID string |

**Bash / macOS / Linux / Git Bash**

```bash
curl -X POST https://chisquarex-api.onrender.com/api/ingest \
  -H "Content-Type: application/json" \
  -d '{"source": "email", "raw_text": "Hi, I am Priya Sharma, operations lead at Northstar Logistics (priya@northstarlogistics.example). We want to automate freight quote intake for 40 dispatchers. Budget around $20k, hoping to start next month."}'
```

**Windows PowerShell** (uses `curl.exe`, not the `curl` alias)

```powershell
$body = '{"source": "email", "raw_text": "Hi, I am Priya Sharma, operations lead at Northstar Logistics (priya@northstarlogistics.example). We want to automate freight quote intake for 40 dispatchers. Budget around $20k, hoping to start next month."}'
$body | curl.exe -X POST https://chisquarex-api.onrender.com/api/ingest -H "Content-Type: application/json" --data-binary "@-"
```

Both commands were run against the live API on 2026-12-04: the first call returned `201`, the
repeat returned `200` with `duplicate: true`. The sample uses a synthetic person and a reserved `.example` domain. Its DNS and website checks
are expected to fail, so the lead is routed to `NEEDS_REVIEW` with the failures listed in
`enrichment_errors`.

**Response.** It contains `lead_id`, `status`, `extracted`, `enrichment` and `routing_reason`,
plus bookkeeping fields (`submission_id`, `duplicate`, `processing_status`, `webhook_status`,
`request_id`, …).

| Code | Meaning |
|---|---|
| `201` | New lead processed |
| `200` | Duplicate of an existing lead: the existing lead is returned with `duplicate: true` |
| `202` | Accepted, processing still running |
| `400` | Invalid JSON, or `raw_text` missing, empty or not a string; also an invalid `source` or `external_id` |
| `413` | Body or `raw_text` too large |
| `429` | Rate limited |
| `503` | Database unavailable |

Every error has the shape `{"error": {"code", "message", "details", "request_id"}}`.

## Features

- **Single-lead intake.** Paste text, choose the source (email / form / DM / transcript) or pick
  one of three sample presets.
- **CSV upload.** Columns `source`, `raw_text` and optional `external_id`. The file is checked
  before anything is queued (header validation, max 200 rows, 1 MiB). Malformed rows are stored
  as `INVALID` with a reason and never abort the file. Per-row status and progress stream live
  over SSE.
- **LLM extraction.** Gemini is the primary provider and Groq the fallback. Output is validated
  with Pydantic and normalised in code. Missing values become `null` and are listed in
  `missing_fields`. If every provider fails, a schema-valid fallback sends the lead to review, so
  leads are never dropped.
- **Live enrichment.** DNS/MX lookup, free-email-provider flag, and a website check with a
  strict timeout that records the HTTP status and `<title>`. Failures are recorded in
  `enrichment_errors` and the pipeline still completes.
- **Deterministic routing.**
  - `REJECTED`: spam, gibberish or no actionable request.
  - `AUTO_QUALIFIED`: SALES or PARTNERSHIP intent, confidence ≥ 0.75, a contact present, and
    either a valid non-free email or a live website.
  - `NEEDS_REVIEW`: everything else.
- **Human review.** Inspect the raw text, edit the extracted fields, then approve or reject.
  Every edit creates a new immutable review version.
- **Webhooks.** Configurable destination (any HTTPS URL, Discord or Slack). Fired automatically
  on `AUTO_QUALIFIED` or `APPROVED`. A durable queue retries failed deliveries, every attempt is
  logged, and a manual **Retry webhook** button is available.
- **Execution trace.** For each lead: raw input, extracted JSON, enrichment results and errors,
  routing reason, webhook attempts and timestamps.
- **Dashboard.** Filters (All / Auto-qualified / Needs review / Approved / Rejected, plus source
  and search) and CSV export of the active filtered view.
- **Public evaluation mode.** The deployed frontend is built with `VITE_APP_MODE=evaluation`. It
  contains no login or signup screens and no auth code, and it uses one server-chosen evaluation
  workspace.
- **Multi-tenant SaaS mode.** A separate build (`VITE_APP_MODE=saas`) adds Supabase Auth,
  workspaces, members, invites and per-workspace ingest keys. PostgreSQL row-level security,
  keyed on the server-resolved workspace, isolates tenants. This mode is implemented and tested
  but is not the deployed evaluation site.

## Technology stack

| Layer | Technology |
|---|---|
| Frontend | React, Vite, React Router; hosted on Cloudflare Pages |
| Backend API | Python, FastAPI, psycopg 3, Pydantic; Docker image on Render (free tier) |
| Database | PostgreSQL on Supabase (session pooler, TLS) |
| Auth (SaaS mode) | Supabase Auth; the API verifies ES256 JWTs against JWKS |
| LLM | Google Gemini (primary), Groq (fallback) |
| Background work | Postgres-backed job queue (`FOR UPDATE SKIP LOCKED`, leases) drained by a GitHub Actions worker |
| CI | GitHub Actions (backend lint and tests, frontend lint, tests and build) |

Some cross-cutting choices:

- All validation happens on the server.
- Batch progress is pushed to the browser over Server-Sent Events.
- The API connects as a least-privilege database role (`app_runtime`): no `BYPASSRLS`, owns no
  tables, and the history tables are append-only.
- Every outbound HTTP call goes through one SSRF-safe client.

## Architecture

```
Browser (React/Vite, Cloudflare Pages)
        │  HTTPS (exact-origin CORS allowlist)
        ▼
FastAPI API (Render) ──► Gemini → Groq → schema-valid fallback
        │                DNS/MX + website checks (SSRF-safe client)
        │                deterministic triage engine
        ▼
PostgreSQL (Supabase, RLS) ◄── job queue ◄── worker (GitHub Actions, dispatched on upload)
                                     └──► webhook deliveries with retries
```

Single leads are processed inline within a 30-second budget. CSV rows and webhook deliveries
become durable jobs that the worker processes with bounded concurrency and per-provider rate
limits.

The design rationale (CSV concurrency, deduplication, LLM reliability, API security and a real
bug that was fixed) is in **[DECISIONS.md](DECISIONS.md)**.

## Local development

**Prerequisites:** Git, Python 3.11+ (CI uses 3.12), Node.js 20+, and PostgreSQL 16, either local or via Docker.
You also need a Gemini and/or Groq API key for extraction; without one, leads take the fallback
path.

```bash
git clone https://github.com/yug-birla/chisquarex-lead-triage.git
cd chisquarex-lead-triage

# Configuration: copy the template and fill in your own values (never commit them)
cp .env.example backend/.env
```

`.env.example` documents every setting. Locally the essentials are:

- `DATABASE_URL`
- `TEST_DATABASE_URL` (for integration tests)
- `GEMINI_API_KEY_1` and/or `GROQ_API_KEY`
- `FRONTEND_ORIGIN`

```bash
# Backend
cd backend
python -m venv .venv
. .venv/bin/activate                 # Windows Git Bash: . .venv/Scripts/activate
pip install -e ".[dev]"
python -m app.persistence.migrate    # apply backend/migrations/ (idempotent)
uvicorn app.main:app --reload --port 8000   # on Windows use: python scripts/dev_server.py
python -m app.jobs.worker            # optional, separate shell: drains CSV and webhook jobs

# Frontend (new shell)
cd frontend
npm install
VITE_API_BASE_URL=http://localhost:8000 npm run dev    # http://localhost:5173
```

Set `VITE_APP_MODE=evaluation` for the open evaluation build. Use `VITE_APP_MODE=saas` together
with `VITE_SUPABASE_URL` and `VITE_SUPABASE_PUBLISHABLE_KEY` for the authenticated build.

## Testing

```bash
cd backend && ruff check . && pytest        # integration tests need TEST_DATABASE_URL
cd frontend && npm run lint && npm test -- --run
```

Latest verified local results:

- Backend: 468 unit tests pass. The integration suites against a real PostgreSQL database
  (including the tenancy/RLS, public-evaluation and runtime-role tests) also pass.
- Frontend: 125 tests pass; ESLint is clean; the evaluation and SaaS production builds succeed.

## Project documents

- [DECISIONS.md](DECISIONS.md): one-page engineering decisions (required by the problem
  statement)
- [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md): milestones, contracts and approved
  decisions
- [docs/PROBLEM_STATEMENT_ACCEPTANCE_MATRIX.md](docs/PROBLEM_STATEMENT_ACCEPTANCE_MATRIX.md):
  each requirement mapped to its evidence
- [docs/PRODUCTION_CUTOVER.md](docs/PRODUCTION_CUTOVER.md): deployment configuration (Render,
  Cloudflare Pages, Supabase, worker)

## Known limitations

- **External webhooks not yet verified live.** Delivery to an external destination (for example
  webhook.site, Discord or Slack) has not been checked against the deployment. It is covered by
  automated tests against a local receiver.
- **Acceptance matrix not fully run live.** The API's health and readiness checks pass on the
  deployment, but not every row of the live acceptance matrix has been run against it.
- **Single API instance.** Rate limits and SSE stream tickets are held in process memory, so the
  API is designed to run as one instance (see "With two more weeks" in DECISIONS.md).
