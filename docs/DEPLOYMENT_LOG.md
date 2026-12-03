# Deployment log

Records deployment-gate checks and deployment results **only after they are actually observed**. It never contains secrets.

## Deployment gates (IMPLEMENTATION_PLAN.md §14.2)

| Gate | Check | Status | Observed on | Notes |
|---|---|---|---|---|
| DG-1 | Render Free signup and Docker web service with no payment method | OPEN (owner action) | – | Requires the owner's own Render account sign-in; cannot be performed by the assistant. Stop and report on any payment prompt. |
| DG-2 | Supabase Free, spend cap on, session pooler reachable over IPv4 | BLOCKED (re-checked 2026-12-03) | 2026-12-03 | `DATABASE_URL` is now set, but its host is the IPv6-only **direct** host (`db.<ref>.supabase.co`, user `postgres`), not the session pooler. Production config rejects it (C-4), and it would not work from Render or GitHub runners. Re-checked at the start of M9 (2026-12-03): still the direct host, user without project suffix. It was not connected to. Replace it with Supabase → Connect → **Session pooler** (`aws-<n>-<region>.pooler.supabase.com:5432`, user `postgres.<ref>`). |
| DG-3 | Cloudflare Pages static deploy, no Functions or paid plan | OPEN | – | – |
| DG-4 | Public GitHub repo, free standard runners, PAT with Actions:write only | PARTIAL | 2026-12-02 | Repo `yug-birla/chisquarex-lead-triage` is public (unauthenticated API GET returns 200). CI runs on GitHub-hosted runners (run 46912193263 green). 2026-12-03: `GITHUB_DISPATCH_TOKEN` is now set locally with the fine-grained `github_pat_` shape (scope not verifiable without calling GitHub; not called). `GITHUB_OWNER`/`GITHUB_REPO` in `.env` are still `replace-me`. `queue-worker.yml` exists only in local commits, so a real dispatch cannot be tested until the owner authorizes a push. |
| DG-5 | Gemini key (one per project) and Groq key; model IDs and limits recorded | PASSED (keys/models); RPM limits not yet read from AI Studio | 2026-12-02 | See "Verified model IDs and limits". |

## Verified model IDs and limits

Verified 2026-12-02 against the live model lists (`GET /v1beta/models`, `GET /openai/v1/models`) and with real extraction calls on synthetic PS Sample 1. No key values were printed.

| Provider | Credentials | Model selected | Result |
|---|---|---|---|
| Gemini | `GEMINI_API_KEY_1` and `_2` both valid (49 generateContent models). **Only key 1 is used** (PC-04) until the owner confirms the keys belong to separately entitled projects (`GEMINI_MULTI_PROJECT_KEYS=true`). | `gemini-3.5-flash-lite` | 4/4 first-call VALID after the read fix (1.4–3.8 s). Rejected alternatives: `gemini-3.1-flash-lite` and `gemini-3.5-flash` returned 503 "high demand"; `gemini-2.5-flash-lite` returned 404 "no longer available to new users". |
| Groq | `GROQ_API_KEY` used (Groq limits are per organization; `_1`/`_2` unused) | `openai/gpt-oss-120b`, `reasoning_effort=low` | VALID in about 1.1 s. `openai/gpt-oss-20b` and `qwen/qwen3.8-27b` were also VALID. |

Live tests (`pytest -m live tests/live`): real Gemini extraction ✔; real Groq extraction ✔; real Gemini 404 falls back to Groq ✔; real auth rejection on both providers gives a safe FALLBACK, the credential is disabled, and no key appears in records ✔; prompt-injection boundary ✔.

Not verified live: real daily-quota exhaustion. Triggering it would burn the evaluation quota. The reset-boundary logic is covered by unit tests using the providers' documented error bodies (Gemini `PerDay` quotaId leads to a cooldown until the next 00:00 America/Los_Angeles plus 5 min). The free-tier RPM/RPD numbers are only visible in AI Studio; `GEMINI_RPM=8` stays a conservative assumption until the owner reads them.


## Local verification (not deployment)

- 2026-12-02: API Docker image (`backend/Dockerfile`) run locally with `APP_ENV=prod` against local PostgreSQL 16. `/api/health` returned 200, and `/api/ready` returned 200 after `RUN_MIGRATIONS_ON_START`. Memory about 45 MiB; uid 10001.
- 2026-12-02: Live enrichment tests passed from the development machine (real DNS/HTTP).
- 2026-12-02: Live end-to-end `POST /api/ingest` (production wiring: Gemini `gemini-3.5-flash-lite`, live DNS via 1.1.1.1/8.8.8.8, live HTTP) against a disposable local database `lead_triage_dev`. All 6 PS inputs gave VALID extractions. Northstar → AUTO_QUALIFIED (real MX + HTTP 200). PS sample 2 (gmail) → NEEDS_REVIEW. Spam → REJECTED. Support → NEEDS_REVIEW. The Acme and FreightPulse example domains are not resolvable or live today → NEEDS_REVIEW with explicit enrichment errors.
- 2026-12-03 (M9): `python -m app.jobs.worker --max-runtime 120` with production wiring (real Gemini, live DNS via 1.1.1.1/8.8.8.8, live HTTP) against the local `lead_triage_dev` database. One synthetic lead whose job had been handed to the worker was claimed (attempt 2), extracted (VALID, `gemini-3.5-flash-lite`), enriched (MX + HTTP 200) and finalized AUTO_QUALIFIED; job SUCCEEDED; `worker_runs` row: trigger `local`, exit `IDLE`, 1 succeeded / 0 failed, 9.3 s. This is a local process, **not** a GitHub Actions run.
- Supabase (DG-2) not tested: no session-pooler `DATABASE_URL` is configured.

## Deployments

_None yet._

- 2026-12-03 (M10): local API (port 8010), Vite dev server (port 5180) and `python -m app.jobs.worker` against local `lead_triage_dev` with production wiring (Gemini, live DNS via 1.1.1.1/8.8.8.8, live HTTP). `sample-leads.csv` (3 PS rows): Northstar → AUTO_QUALIFIED, spam → REJECTED, billing → NEEDS_REVIEW, batch COMPLETED. A 6-row mixed file gave 3 invalid rows (INVALID_SOURCE, INVALID_RAW_TEXT, MALFORMED_ROW) and 3 completed rows, 2 of them duplicates linked to existing leads. A missing-header file returned 400 CSV_MISSING_HEADERS with no rows. Local only, **not a deployment**.
- 2026-12-03 (M12): local API :8020 + Vite :5190 + `python -m app.jobs.worker --max-runtime 150` against local `lead_triage_dev` (real Gemini, live DNS/HTTP for enrichment). Settings PUT: 401/403 secret checks, 5/min throttle, http/localhost/127.0.0.1/10.0.0.1/169.254.169.254/:8443 rejected; a synthetic webhook.site URL saved with delivery **disabled** (DNS lookup only, no HTTP sent). Synthetic Northstar lead → 201 AUTO_QUALIFIED, response `webhook_status=PENDING`; API attempt 1 → FAILED `WEBHOOK_DISABLED`; manual retry → attempt 2 (MANUAL); `lead_status` unchanged. Worker drained 7 pre-M12 queued deliveries (exit IDLE, 7 succeeded). **External webhook delivery (webhook.site/Discord/Slack) not verified.** Not a deployment. Note: `--max-runtime` must exceed `WORKER_DRAIN_RESERVE_S` (90 s) or the worker claims nothing.
- 2026-12-03 (M13): the legacy pre-M12 worker (started 02:04, before the M12 commits) was stopped. Local API restarted on M13 code at :8020 (local `lead_triage_dev`), Vite :5190. Approve with edits → APPROVED, review v1, `lead.approved` delivery attempt 1 FAILED `WEBHOOK_DISABLED` (saved synthetic destination is disabled; no HTTP sent), retry offered, `lead_status` unchanged; repeat approve → 409 REVIEW_NOT_ALLOWED; reject → REJECTED, no delivery. **External webhook delivery not verified.** No worker is running locally. Not a deployment.
- 2026-12-03 (M14, local acceptance audit — not a deployment): backend 672 passed (17 `live`-marker tests deselected by default config, none skipped), frontend 99 passed; Ruff, ESLint and Vite build clean. Frontend flake fixed (15/15 contended, 10/10 sequential, 10/10 targeted). `app_backend` privileges verified behaviourally on `lead_triage_test`, with a grant/revoke negative control. Production bundle and the running API log scanned for key/DB-URL/webhook-URL patterns: no secrets (only the error-code names `OPERATOR_SECRET_*`); no ERROR/500 lines in the API log. API :8020 and Vite :5190 healthy (`/api/health`, `/api/ready` 200). **Not run:** §19 dataset and Playwright smoke against a live deployment (nothing deployed); external webhook delivery (not authorized). Supabase not contacted.
