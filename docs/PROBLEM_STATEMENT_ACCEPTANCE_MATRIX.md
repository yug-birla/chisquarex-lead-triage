# Problem statement acceptance matrix

Source: `CSX WI '26 PS.pdf` (Messy Lead Intake & Triage Pipeline). Audited 2026-12-03 against
commit `ec8e851` (M15.1) after production migration 0004 and evaluation-workspace provisioning.

Status key:
- **MET (local)**: implemented and verified by automated tests and/or local end-to-end runs.
- **BLOCKED (deploy)**: needs the live deployment to verify; not claimed yet.
- **GAP**: missing; must be done before submission.
- **RISK**: implemented, but a reviewer could read the PS differently; owner decision needed.

Nothing here is marked as live-accepted: the M15.1 API and frontend are not deployed.

## §2.1 Multi-channel ingestion

| Requirement | Status | Evidence |
|---|---|---|
| Single-lead form: paste text, choose source (email/form/dm/transcript) | MET (local) | `LeadIntakePage.jsx`; public at `/intake` with no sign-in (M15.1) |
| 2–3 clickable sample presets | MET (local) | 3 presets: Logistics startup, Clinic inquiry, Spam message |
| CSV upload (`source`, `raw_text`, optional `external_id`) | MET (local) | `BulkUpload.jsx`, `POST /api/batches`; anonymous upload test in `test_public_evaluation.py` |
| Header validation, controlled concurrency + rate limiting | MET (local) | `domain/csv_batch.py` (CSV_MISSING_HEADERS etc.), worker lane concurrency, 5 uploads/10 min/IP |
| Batch progress / per-row status; malformed rows isolated | MET (local) | SSE batch stream (public stream tickets in M15.1), per-row INVALID_* statuses (M10 log) |
| Public `POST /api/ingest`, no auth | MET (local) | M15.1 public principal; anonymous ingest → 201 (test + local run) |
| 400 JSON error when `raw_text` missing / empty / not a string | MET (local) | `domain/intake.py` validation; ingest tests |
| Response shape (lead_id, status, extracted, enrichment, routing_reason; 200/201) | MET (local) for new leads; **RISK** for duplicates | A new anonymous lead returns the full shape (201). An anonymous **duplicate** returns 200 with ids only (`accepted`, `duplicate`, `lead_id`, …), as M15.1 required. An evaluator resubmitting a PS sample gets no `status`/`extracted`/`enrichment`. Dedup is per workspace, so a public duplicate can only match a lead already visible on the public dashboard. Returning the full shape there would expose nothing new. Owner decision. |

## §2.2 LLM extraction and validation

| Requirement | Status | Evidence |
|---|---|---|
| Free-tier LLM extraction | MET (local) | Gemini `gemini-3.5-flash-lite` with Groq fallback (`app/llm/`) |
| Strict backend validation; malformed → retry or safe fallback to NEEDS_REVIEW | MET (local) | Pydantic validation in `domain/extraction.py`; FALLBACK outcome routes to NEEDS_REVIEW |
| Missing values null and listed in `missing_fields` | MET (local) | extraction normalisation + tests |

## §2.3 Live enrichment

| Requirement | Status | Evidence |
|---|---|---|
| Live DNS/MX check; free-provider flag | MET (local) | `enrichment/email_domain.py`, `domain/free_email.py`; live runs M8–M12 |
| Live HTTP check with strict timeout; status code + `<title>` | MET (local) | `enrichment/website.py` through the Secure HTTP Client (SSRF-safe, bounded total timeout) |
| Graceful degradation into `enrichment_errors` | MET (local) | dead-domain cases in the M8 live run |
| Live enrichment on production infrastructure | BLOCKED (deploy) | |

## §2.4 Deterministic triage and review

| Requirement | Status | Evidence |
|---|---|---|
| Deterministic routing (REJECTED / AUTO_QUALIFIED with ≥ 0.75 / NEEDS_REVIEW) | MET (local) | `triage/engine.py` (`AUTO_QUALIFY_CONFIDENCE = 0.75`), unit tests |
| Filterable dashboard: All, Auto-qualified, Needs review, Approved, Rejected | MET (local) | `LeadManagementPage.jsx` |
| Review: inspect raw text, edit fields, Approve (→ APPROVED + webhook) / Reject | MET (local) | `ReviewEditor.jsx`, `POST /api/leads/{id}/review`; works anonymously in the evaluation workspace (M15.1 test) |

## §2.5 Webhook, persistence, trace

| Requirement | Status | Evidence |
|---|---|---|
| Settings input for any destination URL (webhook.site, Discord, Slack) | MET (local) | `WebhookSettings.jsx`; public visitors may edit the evaluation workspace's webhook (M15.1); SSRF validation kept |
| Auto POST on AUTO_QUALIFIED or APPROVED | MET (local) | delivery service + worker; adapters for Discord/Slack |
| Failed deliveries logged; manual Retry Webhook button | MET (local) | `webhook_attempts`, `WebhookDelivery.jsx` retry |
| External delivery to a real destination | BLOCKED (deploy) | never verified: all local runs kept delivery disabled (DEPLOYMENT_LOG M12/M13) |
| Full execution trace per lead | MET (local) | `GET /api/leads/{id}/trace`, `Timeline.jsx` |
| Real database, data persists | MET (local) | PostgreSQL; production Supabase migrated to 0004 |
| Export to CSV of the active filtered view | MET (local) | `ExportButton`, `GET /api/leads/export` |

## §3 Open access (no login screen)

| Requirement | Status | Evidence |
|---|---|---|
| Live URL lands directly on the dashboard | MET (local); BLOCKED (deploy) | `/` renders the dashboard signed out (App tests, local headless check) |
| `POST /api/ingest` without sessions or login | MET (local); BLOCKED (deploy) | public principal; production needs `PUBLIC_EVALUATION_MODE=true` on Render |
| "Do not build a signup or login screen" | **RISK** | M15.1 keeps `/login`, `/signup`, `/reset-password` for the SaaS mode, and the public banner links to "Sign in". Evaluators never need it, but the PS literally says not to build one. Option: hide the sign-in link (or the auth routes) in the evaluation build with a frontend flag. Owner decision. |

## §4 DECISIONS.md

| Requirement | Status | Evidence |
|---|---|---|
| `DECISIONS.md` (max 1 page): architecture, the 4 open decisions, one real bug fixed, next 2 weeks | **GAP** | No `DECISIONS.md` in the repository. Material exists in `IMPLEMENTATION_PLAN.md`, `docs/PROJECT_BLUEPRINT.md` and `docs/DEBUG_LOG.md` and needs condensing to one page. |

## §5 Non-functional and deployment

| Requirement | Status | Evidence |
|---|---|---|
| Frontend and backend publicly reachable | BLOCKED (deploy) | M15.1 not deployed (Render + Cloudflare Pages pending) |
| Free tier only | MET (design); BLOCKED (deploy) | Supabase free, Render (PC-01 pending approval), Cloudflare Pages, GitHub Actions worker, Gemini/Groq free tiers |
| No secrets in the frontend bundle; `.env` not committed | MET (local) | bundle checked (M15); `.env` git-ignored; only `VITE_*` public values |
| Incremental git history | MET | 50+ progressive commits |

## §7 Submission checklist

| Item | Status |
|---|---|
| Live application URL, open without login | BLOCKED (deploy) |
| Public GitHub repo with README containing a working `curl` for the live `POST /api/ingest` | **GAP** + BLOCKED (deploy): README says the live URL and curl will be added after deployment; nothing pushed since M14.1 |
| DECISIONS.md | **GAP** |

## Production database state (2026-12-03)

- Supabase `neqtxoeigylzluzghqci`: ledger 0001–0004, checksums match the repository.
- One workspace: `3e5ad84d-cfa9-4251-9097-b66b1e9f0a6a`, kind `evaluation`, 0 members, 0 leads,
  webhook unset. No legacy workspace, no customer data.
