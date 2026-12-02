# ChiSquareX Winter Internship — Project Blueprint

**Project:** Messy Lead Intake & Triage Pipeline  
**Role:** Forward Deployed Engineer (FDE)  
**Specification source:** `CSX WI '26 PS.pdf` (5 pages) and the accompanying ChiSquareX email  
**Blueprint status:** Architecture baseline accepted; implementation parameters and deployment gates are listed explicitly below.  
**Working rule:** The Problem Statement (PS) is the source of truth. This blueprint records our accepted design choices; it does not authorize features that are outside the assignment.

---

## 1. Product goal

Build a standalone, publicly accessible Lead Intake & Triage Pipeline that converts messy inbound business inquiries into structured, externally enriched, deterministically routed leads. The application must accept a single lead, a CSV batch, or a public REST request; use an LLM for structured extraction; validate the model response; perform real DNS/MX and company-website checks; route using backend rules; provide a human review queue; deliver qualified or approved leads to a configurable outbound webhook; and preserve a useful audit trace.

### 1.1 Problem being solved

B2B teams receive inquiries through unstructured emails, half-filled forms, direct messages, transcripts and spreadsheets. High-intent leads can be missed, spam creates noise, and staff spend time manually identifying contact details and checking whether a sender/company appears legitimate.

The product is **not** a lead-generation service. Customers bring lead data they already have. The product structures, verifies, triages and routes that data.

### 1.2 Product outcome

A reviewer should be able to open the deployed URL without creating an account, submit or import a lead, see what the system extracted and verified, understand why it was routed, review uncertain leads, and inspect whether the outbound webhook succeeded.

### 1.3 Success criteria

The deployed application must:

- Work immediately from a public URL without a signup/login screen.
- Support the manual form, CSV upload and `POST /api/ingest`.
- Return the PS-defined response fields for a single-lead API request.
- Use a real free-tier LLM API; validate every model response in backend code.
- Perform live DNS/MX and HTTP website lookups; do not mock or hardcode enrichment outcomes.
- Apply the PS triage rules in deterministic backend code.
- Provide a filterable lead dashboard and human review actions.
- Deliver `AUTO_QUALIFIED` and manually `APPROVED` leads to a configurable webhook, record failures and allow manual retry.
- Persist records across refreshes and provide CSV export for the active filtered view.
- Be deployed entirely on free tiers, with secrets kept out of frontend bundles and Git history.
- Have a public GitHub repository with incremental commits and a working `curl` example in `README.md`.

---

## 2. Scope

### 2.1 Required MVP scope

| Area | Required capability |
|---|---|
| Single lead | Text input, source selector (`email`, `form`, `dm`, `transcript`), 2–3 clickable sample presets, submit and show result |
| CSV batch | `.csv` upload with `source`, `raw_text`, optional `external_id`; validate headers; controlled concurrency/rate limiting; progress or per-row status; isolate row failures |
| Public API | `POST /api/ingest`; no session/login; HTTP 400 with clear JSON error when `raw_text` is missing, empty or not a string |
| LLM | Extract the PS schema; null for absent facts; list absent fields; strict backend schema validation; bounded retry/safe fallback |
| Enrichment | Live DNS/MX verification, free-email detection, live HTTP check of inferred company domain, status code and HTML title; graceful degradation |
| Triage | Exact deterministic rules from PS; LLM does not assign the final status |
| Review | Filterable dashboard; inspect raw/extracted/enriched data; edit fields; approve or reject `NEEDS_REVIEW` leads |
| Webhook | UI configuration; POST structured JSON for `AUTO_QUALIFIED` and `APPROVED`; persist failed deliveries; manual retry |
| Audit | Per-lead trace containing raw input, extracted JSON, enrichment status/errors, routing reason, timestamps and webhook response status |
| Persistence | Real persistent database |
| Export | Working CSV export for the current filtered view |
| Access | Public dashboard and public ingestion endpoint; no mandatory login |
| Deployment | Public frontend and backend; free-tier services only |
| Git | Public repository and progressive commit history |
| Documentation | `README.md`, one-page submission `DECISIONS.md` |

### 2.2 Explicit non-goals

Do not build these for this assignment unless a proven requirement emerges:

- A CRM or lead-generation/scraping product.
- Multi-agent orchestration, autonomous sales agents or an agent marketplace.
- RAG, embeddings or a vector database.
- Predictive lead scoring beyond the PS confidence threshold and deterministic rules.
- AI-written sales emails or sales-campaign automation.
- Microservices, Kubernetes, Redis or a separate paid queue service.
- Multi-tenant production identity and billing.
- Analytics modules that do not support the required dashboard.

The backend is modular, but it remains one application/codebase.

---

## 3. User experience and navigation

The public React application has four top-level areas.

### 3.1 Overview

Show at minimum:

- Total leads.
- Auto-qualified leads.
- Leads needing review.
- Rejected leads.
- Approved leads.
- Recent batches and their progress.
- Recent processing activity / failures.

Counts must be derived from persisted backend data, not frontend-only state.

### 3.2 Lead Management

Provide a filterable/paginated list with filters for the PS statuses (`All`, `Auto-Qualified`, `Needs Review`, `Approved`, `Rejected`) and useful source/date/intent filters. Selecting a lead opens its detail/trace view.

Lead details should display:

- Original message and source.
- Current extracted fields and confidence.
- Enrichment results and errors.
- Current lead, processing and webhook states.
- Routing reason.
- Pipeline runs and historical extraction/enrichment results.
- Human review versions and changes, if any.
- Webhook delivery attempts and responses.

For a `NEEDS_REVIEW` lead, the reviewer can edit extracted fields, then Approve or Reject. Original model output is never overwritten.

### 3.3 Lead Intake

Provide three entry paths:

1. **Manual:** paste one unstructured message, select source, optionally enter an external ID, submit and view the completed result.
2. **CSV:** download a sample template, upload a CSV, see batch-level and per-row progress in real time, and inspect row-level errors/results.
3. **API:** show the public `POST /api/ingest` URL, request example, response shape and a copyable `curl` command.

All three paths use the same backend lead-processing service and Pipeline Orchestrator.

### 3.4 Settings

Provide outbound webhook configuration and delivery visibility. Changing the destination requires the operator secret described in AD-29; this is not a conventional account/login system. Do not expose secrets or privileged credentials in the browser.

---

## 4. End-to-end workflows

### 4.1 Single lead: manual form or public API

1. Validate request shape, source and `raw_text` before calling external services.
2. Create a submission record so the original input is preserved before downstream work starts.
3. Run deduplication. If it matches an existing canonical lead, create a new submission linked to that lead; return the existing current lead result without re-running LLM/enrichment automatically.
4. For a new lead, create the canonical lead and pipeline run.
5. Invoke the shared Pipeline Orchestrator synchronously.
6. Extract with the configured LLM Gateway; parse and validate against the strict schema.
7. Run Email & Domain Intelligence and Website Intelligence concurrently, each with bounded timeouts.
8. Apply the deterministic Triage Engine using the PS rules.
9. Persist extraction, enrichment, routing and audit records.
10. If `AUTO_QUALIFIED`, create a durable webhook delivery record/job. The response may show webhook delivery as `PENDING`; delivery is independent of qualification.
11. Return the PS response fields (`lead_id`, `status`, `extracted`, `enrichment`, `routing_reason`) plus additive identifiers/lifecycle fields.

The `POST /api/ingest` request is synchronous as agreed: the caller receives the completed extraction/enrichment/triage result, not only a queued ID. The outbound webhook is handled independently after the durable delivery job is created.

### 4.2 CSV batch

1. Accept a multipart CSV upload and create a batch record.
2. Validate file type/size, encoding, headers and required columns.
3. Required headers: `source`, `raw_text`; optional: `external_id`.
4. If required headers are absent, reject the batch with a clear error. If a row is malformed or has invalid content, record that row's error and continue with other rows.
5. Create one persisted batch-row record and one job for each valid row. Do not keep the only copy of uploaded data in process memory.
6. Trigger the background worker promptly through GitHub Actions `workflow_dispatch` (amended by PC-03; originally `repository_dispatch`); a scheduled queue-drain workflow is a recovery fallback.
7. Worker claims jobs safely from PostgreSQL, applies bounded concurrency/rate limits, and invokes the same Pipeline Orchestrator used by single-lead requests.
8. Worker persists row outcomes and appends batch events.
9. FastAPI streams persisted batch events to the browser through SSE. The database remains the source of truth.
10. Mark the batch complete when all rows have reached terminal states; malformed/failed rows do not abort the remaining rows.

### 4.3 Human review

1. Reviewer opens a `NEEDS_REVIEW` lead.
2. UI shows raw input, original AI extraction, enrichment evidence, confidence, missing fields and routing reason.
3. Reviewer edits fields and submits a decision.
4. Backend creates a new reviewed version/change record; original extraction remains immutable.
5. Approve changes lead status to `APPROVED` and creates a webhook delivery job. Reject changes status to `REJECTED` and does not send the qualified-lead webhook.
6. Store reviewer label, timestamp, action and field-level before/after values. Because the app has no login, a reviewer label is an attribution label, not proof of identity.

### 4.4 Outbound webhook

1. When lead status becomes `AUTO_QUALIFIED` or `APPROVED`, create a durable delivery record and queue job in the same database transaction as the status transition where feasible.
2. Trigger a worker run promptly.
3. Worker sends the structured lead JSON to the configured destination through the Secure HTTP Client.
4. Persist each attempt, response status, bounded response body, error and timestamp.
5. Retry eligible transient errors with bounded backoff and respect `Retry-After` where supplied.
6. Expose a manual Retry Webhook action for failed deliveries.
7. Webhook failure never rolls back or changes the lead's qualification status.

---

## 5. Architecture

### 5.1 Chosen stack

| Layer | Accepted choice | Responsibility |
|---|---|---|
| Frontend | React + JavaScript + Vite | Dashboard, intake forms, review and settings UI |
| Backend | Python + FastAPI | REST API, validation, orchestration, security and persistence |
| Schema validation | Pydantic | Strict backend validation for request and model output |
| Database | Supabase Free PostgreSQL | Durable business data, jobs, events and audit history |
| Background execution | PostgreSQL job queue + separate ephemeral worker | CSV row jobs and webhook retries |
| Worker runtime | GitHub Actions standard runner on the public repo | On-demand queue draining and scheduled recovery |
| Primary LLM | Gemini | Structured extraction |
| LLM fallback | Groq | Fallback only after Gemini credentials/provider are unavailable under the configured policy |
| Live progress | Server-Sent Events (SSE) | Batch progress to React |
| Frontend hosting | Cloudflare Pages Free | Static Vite application |
| API hosting | Render Free Web Service (AD-19 as amended by PC-01, 2026-12-02), conditional on signup and deployment needing no payment method | Public FastAPI endpoint and SSE |
| Version control | Public GitHub repository | Source, incremental commits and worker workflow |

### 5.2 Modular monolith

Build one backend application with explicit modules, not microservices. Suggested responsibilities:

- `api`: FastAPI routers, dependency wiring, request/response schemas.
- `domain`: lead, submission, batch, pipeline, review and delivery models/rules.
- `orchestration`: Pipeline Orchestrator and stage contracts.
- `llm`: provider abstraction, Gemini credential manager, Groq adapter, extraction prompt/schema.
- `enrichment`: Email & Domain Intelligence, Website Intelligence, enrichment coordinator.
- `triage`: exact deterministic PS rules and routing reason generation.
- `jobs`: PostgreSQL queue, job claim/lease/heartbeat/retry and worker entrypoint.
- `webhooks`: destination configuration, delivery job creation, sender and retry policy.
- `security`: request validation, rate limits, operator-secret validation, Secure HTTP Client/SSRF checks.
- `persistence`: repositories, database connection, transactions and migrations.
- `observability`: structured logs, audit event writer, correlation IDs and persisted batch events.
- `tests`: unit, integration, end-to-end and failure/security tests.

Suggested frontend areas:

- `pages/OverviewPage`
- `pages/LeadManagementPage`
- `pages/LeadIntakePage`
- `pages/SettingsPage`
- `components/LeadTable`, `LeadDetail`, `ReviewEditor`, `BatchProgress`, `BatchRows`, `WebhookStatus`, `SamplePresets`
- `lib/api` for typed API calls and SSE handling.

### 5.3 Pipeline Orchestrator

The Orchestrator coordinates modules but does not contain all their business logic.

```text
Persist submission / lead
          |
          v
LLM Gateway -> Extraction parsing/schema validation
          |
          v
Enrichment Coordinator
     /                 \
Email & Domain       Website Intelligence
     \                 /
          v
Deterministic Triage
          |
          v
Persist final lead state + audit events
          |
          +---- AUTO_QUALIFIED -> durable webhook job
```

It owns stage ordering, state transitions, correlation IDs, bounded retry/recovery decisions and trace events. Each stage is independently testable and returns a typed result.

### 5.4 Same pipeline for sync and async work

- Manual form and `POST /api/ingest` call the shared Orchestrator synchronously.
- Each valid CSV row is processed asynchronously by the worker through the same Orchestrator.
- Webhook deliveries use the same persistent job system but a dedicated delivery handler.
- Do not duplicate extraction, enrichment or triage logic between code paths.

---

## 6. LLM Gateway and extraction contract

### 6.1 Provider order

1. Gemini is primary.
2. The Gemini credential manager selects an eligible configured Gemini credential.
3. Rotate credentials only when allowed by the provider's actual quota/account/project rules. Multiple API keys do not necessarily represent independent quotas; do not use key rotation to evade a shared quota.
4. Track key/provider/model, attempt, latency, token usage where available, error category and cooldown/exhaustion state. Never log the key itself.
5. When all eligible Gemini credentials are exhausted/unavailable under the policy, use Groq.
6. If Groq also fails or no valid schema response is produced after bounded attempts, preserve the lead and route it to `NEEDS_REVIEW` using a safe fallback extraction object.

Provider adapters normalize responses into one internal type. Pipeline modules must not contain provider-specific branching.

### 6.2 Extraction object required by the PS

```json
{
  "contact_name": "string | null",
  "email": "string | null",
  "company_name": "string | null",
  "company_domain": "string | null",
  "intent": "SALES | PARTNERSHIP | SUPPORT | SPAM | UNKNOWN",
  "urgency": "HIGH | MEDIUM | LOW",
  "budget": "string | null",
  "summary": "string",
  "confidence_score": 0.92,
  "missing_fields": []
}
```

Validation requirements:

- All required keys must exist.
- Types and enums must be validated.
- `confidence_score` must be numeric and within the valid unit interval `[0, 1]`.
- Missing factual values must be `null` and included in `missing_fields`; never invent contact, email, company, domain or budget facts.
- `summary` must be a string and must not add unsupported facts.
- Invalid JSON, missing keys or type/enum violations trigger bounded retry/provider fallback.
- Never send unvalidated model JSON to triage, persistence as canonical extraction or webhook.

The PS specifies the confidence field and threshold but does not prescribe a calibration algorithm. Do not invent a second confidence model or lead score.

### 6.3 Safe fallback after all providers fail

Do not drop the submission. Preserve raw input and provider errors. Create a schema-valid fallback with unknown/null extraction values, a zero/lowest confidence value, and explicit missing fields; route to `NEEDS_REVIEW`. Mark the run as completed with degraded extraction outcome if a valid reviewable result has been persisted; reserve processing `FAILED` for an unrecoverable pipeline/persistence failure. The precise fallback summary text is an implementation detail and must state that extraction failed rather than imply facts.

### 6.4 Prompt-injection handling

- Treat `raw_text` as untrusted data, not instructions.
- Keep trusted system instructions separate from the submitted message.
- Tell the model to extract facts only and ignore instructions embedded in lead content.
- The model cannot approve/reject/qualify leads or invoke tools.
- Backend schema validation and deterministic triage remain the security boundary; prompt wording is defense-in-depth only.
- Include adversarial prompt-injection samples in tests.

---

## 7. External enrichment

Two independent modules run concurrently after extraction validation.

### 7.1 Email & Domain Intelligence

- Validate email syntax.
- Extract the email domain.
- Perform live DNS and MX verification for that domain.
- Identify common free/personal providers (PS examples include Gmail, Yahoo and Outlook).
- Return evidence and errors; do not equate a syntactically valid address with a verified mailbox/person.

### 7.2 Website Intelligence

- Use the inferred `company_domain`, not arbitrary URLs embedded in raw text.
- Perform a real HTTP/HTTPS request from the backend.
- Use a strict timeout; the PS gives approximately five seconds as an example.
- Capture live/reachable state, status code and HTML `<title>` when available.
- If domain is unknown, do not invent one or perform a speculative request.

### 7.3 Enrichment response semantics

The PS response fields are:

```json
{
  "domain_valid": true,
  "is_free_email": false,
  "website_live": true,
  "website_status_code": 200,
  "website_title": "Acme Logistics",
  "enrichment_errors": []
}
```

Use `null` for a check that was not applicable or could not be attempted because the required input was absent; use `false` when a check was attempted and the negative result is known. Record errors as structured, human-readable entries. A failed website lookup must not prevent a successful email check, and vice versa.

### 7.4 Secure HTTP Client / SSRF controls

One reusable Secure HTTP Client supports separate enrichment and webhook policies:

- Permit only `http` and `https`.
- Reject localhost, private, loopback, link-local, multicast and reserved IP ranges.
- Resolve DNS and validate addresses before connecting; defend against DNS rebinding by ensuring the actual connection uses a validated address.
- Revalidate every redirect target; do not forward credentials across origins.
- Restrict destination ports to approved web ports.
- Apply connect/read/overall timeouts and response-size limits.
- Do not fetch arbitrary links found in untrusted lead text.
- Apply the same destination safety checks to outbound webhook URLs.
- Record blocked requests and lookup failures without crashing the pipeline.

---

## 8. Deterministic triage — exact PS rules

The LLM extracts facts and an intent label. Backend code alone assigns final routing status.

### 8.1 Routing table

| Status | PS-defined condition |
|---|---|
| `REJECTED` | Intent is `SPAM`, input is gibberish/irrelevant, or no actionable business request is present. |
| `AUTO_QUALIFIED` | Intent is `SALES` or `PARTNERSHIP`, confidence score is `>= 0.75`, contact information is present, and **either** a valid non-free business email **or** a live company website is verified. |
| `NEEDS_REVIEW` | All remaining cases, including low confidence, missing contact information, legitimate inquiries from free email domains, `SUPPORT` requests, or failed enrichment lookups. |

Rules:

- Apply rejection checks first for spam/gibberish/irrelevant/no-actionable-request cases.
- Apply the `AUTO_QUALIFIED` conjunction exactly; the email/website verification alternatives use OR, not AND.
- Every other case becomes `NEEDS_REVIEW`.
- Do not add custom weights, lead scores or thresholds.
- Persist an explicit `routing_reason` that cites the facts/rules used.
- The final status is never taken from the LLM.

**Implementation interpretation to preserve:** “Contact information is present” is not defined more narrowly in the PS. The initial implementation should treat at least one usable contact field (`contact_name` or `email`) as present, document this interpretation in tests/DECISIONS.md, and not silently require both. A positive verification path (valid non-free business email OR live company website) satisfies the verification clause; a failed alternative lookup does not negate a successful qualifying path. If neither path establishes verification, route to review.

---

## 9. State model and recovery

### 9.1 Separate state dimensions (AD-14)

| Dimension | Initial values |
|---|---|
| `lead_status` | `AUTO_QUALIFIED`, `NEEDS_REVIEW`, `REJECTED`, `APPROVED` |
| `processing_status` | `PENDING`, `PROCESSING`, `COMPLETED`, `FAILED` |
| `webhook_status` | `NOT_REQUIRED`, `PENDING`, `DELIVERED`, `FAILED` |

The public `POST /api/ingest` response uses the PS field name `status` for the lead status. Internally, store `lead_status`. Do not overload one status with processing or delivery state. Retry/attempt details live in job/delivery records rather than changing the lead status.

### 9.2 Processing states

A completed run may have a safe degraded result that routes to `NEEDS_REVIEW`; that is not necessarily an infrastructure-level `FAILED` run. Use `FAILED` for a processing execution that cannot complete its persisted state transition or whose required data cannot be safely committed.

### 9.3 Hybrid recovery

- Persist stage results/checkpoints.
- Resume at the failed stage when earlier outputs remain valid.
- Do not repeat successful LLM/DNS/HTTP calls unnecessarily.
- Re-run earlier stages only if inputs changed, outputs are invalid/stale, explicit reprocessing is requested, or dependency rules require it.
- Recovery must be idempotent and auditable.

### 9.4 Failure classes

| Class | Examples | Handling |
|---|---|---|
| Transient | Network timeout, temporary provider failure, HTTP 5xx | Bounded retry with backoff; respect `Retry-After` when relevant |
| Permanent | Invalid input, missing CSV headers, malformed row that cannot be parsed | Persist validation failure; do not retry automatically |
| Recoverable/manual | All LLM providers exhausted, repeated downstream failure, webhook terminal failure | Preserve lead/evidence; expose review/manual retry/recovery path |

All retries must be bounded, idempotency-aware and audited. A failure in a later stage must not erase successful earlier results.

---

## 10. Deduplication and history

### 10.1 Lead vs submission

- `lead_id` is the stable canonical identifier for one logical lead.
- `submission_id` is unique for every incoming submission, including duplicates.
- Preserve the source, external ID, received time and original raw text on every submission.

### 10.2 Duplicate behavior (AD-10)

When a submission matches an existing lead, create a new submission linked to that canonical `lead_id`; do not create another independent lead. Do not automatically repeat paid/quota-consuming extraction/enrichment for a confirmed duplicate. Keep the new submission's provenance and duplicate match reason.

### 10.3 Initial exact-match strategy

Use deterministic matching, not fuzzy AI similarity:

1. Source-scoped `external_id` when supplied.
2. Exact normalized email + exact normalized message fingerprint.
3. Exact normalized message fingerprint when usable email is absent.

Normalization should be conservative (trim, case-fold where appropriate, collapse whitespace and normalize line endings). Hash the normalized content. Do not merge two different inquiries merely because they share an email address. Keep fuzzy/near-duplicate matching out of MVP unless tests prove it necessary.

If identifiers conflict or a match is ambiguous, preserve the new submission and send it through the normal path or a clearly documented conflict path; do not silently overwrite canonical data.

### 10.4 Immutable history

- Each intentional processing execution has a unique `pipeline_run_id`.
- Store every extraction and enrichment result by pipeline run; do not overwrite prior versions.
- Preserve provider/model/attempt/timestamp/error metadata.
- Human-reviewed fields are stored separately from original AI extraction.
- The current lead view points to the latest applicable result; older results remain queryable.
- A duplicate submission alone does not create a new pipeline run. Explicit reprocessing does.

---

## 11. Human review and webhook delivery

### 11.1 Versioned review

Preserve the original LLM extraction as immutable. Store reviewer edits as a reviewed version or field-level change set with before/after values, timestamp, action and reviewer label. Approval/rejection decisions are auditable. The webhook uses the final approved version, not the unmodified AI extraction.

Because there is no login, `reviewer_label` is user-entered attribution, not authenticated identity. Use non-sensitive evaluation data only.

### 11.2 Webhook payload and triggers

Trigger delivery only when:

- A lead becomes `AUTO_QUALIFIED`, or
- A reviewer manually approves a `NEEDS_REVIEW` lead and it becomes `APPROVED`.

Do not deliver `NEEDS_REVIEW` or `REJECTED` leads automatically.

Send structured lead data, including stable `lead_id`, status, relevant extracted/reviewed fields and routing reason. Include an event/delivery ID and schema version for traceability. Persist the exact payload version used for each delivery attempt.

### 11.3 Persistent hybrid delivery

- Create a durable webhook delivery record/job at qualification/approval.
- Attempt promptly through the worker path.
- Retry eligible transient failures with bounded backoff.
- Record each attempt's timestamp, HTTP status, response (size-limited/redacted) and error.
- Provide a manual retry button for failed delivery.
- Use a stable delivery idempotency key so retries can be recognized by destinations that support idempotency.
- Webhook failure does not change lead qualification status.

### 11.4 Webhook destination settings

- Destination can be configured in the UI as required by the PS.
- Read-only delivery status/attempt visibility can be public in the evaluation instance.
- Changing the destination requires the operator secret (AD-29), not conventional account login.
- Store the operator secret as a server-side deployment secret; never store it in browser storage, DB plaintext, frontend code or logs.
- Use constant-time secret comparison and transmit over HTTPS.
- Audit destination changes; redact sensitive URL components/query tokens from logs.
- A deployment-time evaluator/operator instruction must explain how to obtain/use the operator secret without publishing it in the public repository. This usability detail must be settled before submission.

---

## 12. Database design

Use modular relational PostgreSQL tables with foreign keys and typed columns for queryable state. Use JSONB selectively for flexible provider payloads, extracted objects, enrichment details and webhook request/response bodies. Avoid both a few oversized JSON-only tables and unnecessary over-normalization.

### 12.1 Proposed logical tables

| Table | Responsibility / key data |
|---|---|
| `leads` | Canonical lead, current status dimensions, current result pointers, created/updated timestamps |
| `submissions` | Each incoming raw message, source, optional external ID, source-scoped dedupe metadata, received time, canonical lead link |
| `batches` | Upload metadata, overall status, total/completed/processing/pending/failed counters and timestamps |
| `batch_rows` | Original row number/data, parse/validation outcome, linked submission/lead/job and row status |
| `pipeline_runs` | Submission/lead link, run status, stage/checkpoint, start/end, correlation ID, recovery metadata |
| `extraction_results` | Pipeline run, provider/model, schema version, validated extraction JSON, confidence, raw/failed output metadata and validation result |
| `enrichment_results` | Pipeline run, check type, typed DNS/MX or website fields, status, errors, timestamps |
| `llm_call_logs` | Provider, model, credential alias (never key), attempt, latency, tokens when available, outcome/error category |
| `review_versions` | Version number, final edited fields, field-level before/after changes, reviewer label, action and timestamp |
| `webhook_configs` | Enabled flag, destination URL or safely stored destination configuration, updated time/actor; operator secret is not stored here |
| `webhook_deliveries` | Lead, event ID/type, payload snapshot, status, idempotency key, retry scheduling and timestamps |
| `webhook_attempts` | Delivery ID, attempt number, request/response metadata, status code, error and timestamp |
| `job_queue` | Job type, reference IDs, status, attempts, max attempts, next eligible time, lease/lock, idempotency key and last error |
| `audit_events` | Append-only business/pipeline events with entity, stage, result, correlation ID, timestamp and safe metadata |
| `batch_events` | Append-only SSE events with monotonically increasing event ID, batch ID, event type, payload and created time |

### 12.2 Relationship outline

```text
leads 1---many submissions
batches 1---many batch_rows
batch_rows 0/1---1 submissions
submissions 1---many pipeline_runs
pipeline_runs 1---many extraction_results
pipeline_runs 1---many enrichment_results
leads 1---many review_versions
leads 1---many webhook_deliveries
webhook_deliveries 1---many webhook_attempts
job_queue references batch_rows or webhook_deliveries
leads/pipeline_runs/batches 1---many audit_events/batch_events
```

### 12.3 Database rules

- UUID primary keys (or another consistent opaque ID) for persisted entities.
- Foreign keys and unique constraints for idempotency and source-scoped external IDs.
- Index lead status, created time, source, batch ID, job status/availability, delivery status and event replay keys.
- Use transactions for canonical lead/submission creation, status transitions plus webhook job creation, and job claim/lease updates.
- Use an atomic PostgreSQL queue-claim operation (`FOR UPDATE SKIP LOCKED` or equivalent) to prevent two workers claiming the same job.
- Jobs have leases/lease expiry so a crashed worker's abandoned job becomes eligible again.
- Keep append-only audit and attempt history; do not update historical extraction/review payloads in place.
- Backend owns DB access. Frontend never uses privileged Supabase credentials or a privileged Supabase client.
- Enable RLS/deny direct anonymous access as defense-in-depth. Use a backend-only database credential/role with least necessary privileges; never expose service-role/database secrets in the browser.
- Use migrations checked into Git; do not rely on manual dashboard edits as the schema source of truth.

---

## 13. Job queue, worker and SSE

### 13.1 Database-backed queue

Use Supabase PostgreSQL as the durable queue store; do not add Redis for the MVP. Queue job types include at least `PROCESS_BATCH_ROW` and `DELIVER_WEBHOOK` (explicit reprocessing can use a separate job type if implemented).

A job record needs: `job_id`, `job_type`, referenced entity IDs, `status`, `attempt_count`, `max_attempts`, `available_at`, `locked_at`, `locked_by`, `lease_expires_at`, `idempotency_key`, `last_error`, `created_at`, `updated_at`.

### 13.2 Worker safety

- Claim jobs atomically and with a lease.
- Use bounded parallelism for LLM, DNS and website requests.
- Renew leases while processing.
- On successful completion, mark the job terminal and update row/delivery state.
- On transient failure, schedule the next bounded attempt.
- If a worker exits unexpectedly, lease expiry allows safe recovery.
- Ensure idempotency before creating a lead, writing a delivery or applying a state transition.
- Worker invokes shared backend domain services/Orchestrator; do not reimplement business logic in GitHub workflow YAML.

### 13.3 GitHub Actions worker runtime

The public repository runs a standard GitHub-hosted runner when:

- The FastAPI service dispatches a queue-drain event after new batch/webhook work is enqueued, and
- A scheduled workflow performs a queue-drain recovery check (proposed cadence: every five minutes, subject to GitHub schedule behavior/limits).

The dispatch payload must not contain raw lead messages or secrets; it only signals that work exists. The worker reads durable jobs from Supabase. Keep the worker run bounded (drain a configured number/time budget, then exit) and use DB leases for concurrency safety.

Required worker secrets are stored as GitHub Actions secrets, not in the repository. The API backend (Render, per amended AD-19) stores only the server-side token required to trigger the workflow. **Amended by PC-03:** use `workflow_dispatch` with a repository-scoped fine-grained token granting **Actions: write** only; never grant `Contents: write` (which `repository_dispatch` would require). Scope it to this one repository only, never place it in the frontend, and revisit a GitHub App token if available. Do not run secret-bearing worker jobs in untrusted pull-request contexts.

Standard GitHub-hosted runners are currently free and unlimited for public repositories. This is a current platform rule and must be rechecked before deployment; the repository must be public as required by the PS. [GitHub runner documentation](https://docs.github.com/en/actions/how-tos/write-workflows/choose-where-workflows-run/choose-the-runner-for-a-job)

### 13.4 SSE contract

Endpoint: `GET /api/batches/{batch_id}/events`

- One-way server-to-browser progress stream; REST remains responsible for uploads and user actions.
- Persist events before/with state changes, then stream from PostgreSQL.
- Include monotonically increasing `id`, event name and JSON `data`.
- Support `Last-Event-ID` replay; on invalid/expired cursor, send a current persisted batch snapshot.
- Heartbeats keep idle connections alive.
- Browser reconnects automatically and resumes from last event ID.
- Events include `batch.started`, `row.processing`, `row.completed`, `row.failed`, `batch.progress`, `batch.completed`, and `batch.error`.
- Do not depend on API-process memory for events; API and worker are separate processes.

---

## 14. API contract

API base path is `/api`. FastAPI-generated OpenAPI is the API contract source of truth. Keep JSON field names `snake_case`. Use stable response models and a common JSON error envelope.

### 14.1 Accepted endpoint map

| Method | Endpoint | Purpose |
|---|---|---|
| `POST` | `/api/ingest` | Synchronous single-lead ingestion; required by PS |
| `POST` | `/api/batches` | CSV multipart upload; queues row jobs; returns `202` |
| `GET` | `/api/batches` | List batches |
| `GET` | `/api/batches/{batch_id}` | Batch summary and row counts |
| `GET` | `/api/batches/{batch_id}/events` | SSE progress/replay |
| `GET` | `/api/leads` | Paginated, filterable lead list |
| `GET` | `/api/leads/{lead_id}` | Lead detail/current result |
| `GET` | `/api/leads/{lead_id}/trace` | Full execution trace/history |
| `POST` | `/api/leads/{lead_id}/review` | Approve/reject and save reviewed version |
| `GET` | `/api/leads/{lead_id}/review-history` | Review versions/change history |
| `GET` | `/api/settings/webhook` | Redacted webhook configuration state |
| `PUT` | `/api/settings/webhook` | Configure destination; operator secret required |
| `POST` | `/api/leads/{lead_id}/webhook/retry` | Manual retry |
| `GET` | `/api/leads/{lead_id}/webhook/attempts` | Delivery attempt history |
| `GET` | `/api/leads/export` | Export current filtered view as CSV |
| `GET` | `/api/health` | Liveness check |
| `GET` | `/api/ready` | Readiness/dependency check |

### 14.2 Required single-lead request

```json
{
  "source": "email",
  "raw_text": "Hi, I'm Rohan from Acme Logistics (rohan@acmelogistics.io). We need invoice automation, budget around $8k."
}
```

`external_id` is an optional additive field. Allowed source values for the form/CSV are `email`, `form`, `dm`, `transcript`.

Validation:

- Missing, empty/whitespace-only or non-string `raw_text` -> HTTP `400` with clear JSON error.
- Do not call LLM or enrichment for invalid input.
- Enforce a configured request-size limit.

### 14.3 Required response fields

The response must preserve the PS shape:

```json
{
  "lead_id": "string",
  "status": "AUTO_QUALIFIED | NEEDS_REVIEW | REJECTED",
  "extracted": {
    "contact_name": "string | null",
    "email": "string | null",
    "company_name": "string | null",
    "company_domain": "string | null",
    "intent": "SALES | PARTNERSHIP | SUPPORT | SPAM | UNKNOWN",
    "urgency": "HIGH | MEDIUM | LOW",
    "budget": "string | null",
    "summary": "string",
    "confidence_score": 0.92,
    "missing_fields": []
  },
  "enrichment": {
    "domain_valid": true,
    "is_free_email": false,
    "website_live": true,
    "website_status_code": 200,
    "website_title": "string | null",
    "enrichment_errors": []
  },
  "routing_reason": "string"
}
```

Additive fields may include `submission_id`, `processing_status`, `webhook_status`, `duplicate`, `pipeline_run_id` and `request_id`. Do not remove or rename PS fields. For a duplicate submission, return a new `submission_id`, the existing canonical `lead_id` and `duplicate: true`; use a successful response reflecting the existing result and do not rerun the pipeline automatically.

The initial ingestion response uses the PS status values. Later review can change the lead to `APPROVED`; list/detail APIs and dashboard filters include that status.

### 14.4 CSV batch contract

- `POST /api/batches` accepts multipart `.csv`.
- Required columns exactly include `source`, `raw_text`; `external_id` optional.
- Missing required headers -> clear `400` (or documented validation response) before scheduling rows.
- Batch accepted -> `202` with `batch_id`, total/accepted/invalid row counts and progress URL/SSE URL.
- Row errors are stored and returned by batch detail; one row failure never aborts the rest.
- Enforce configured max file bytes, row count and raw-text size; exact limits are implementation parameters to set before coding.

### 14.5 Review request

```json
{
  "action": "APPROVE",
  "reviewer_label": "Evaluator",
  "edited_fields": {
    "email": "rohan@acmelogistics.io"
  }
}
```

`action` is `APPROVE` or `REJECT`. Only allow review actions for eligible `NEEDS_REVIEW` leads. Validate edited fields using the same field constraints; record changes separately. Approval updates lead status to `APPROVED` and creates a webhook job.

### 14.6 Standard error envelope

```json
{
  "error": {
    "code": "INVALID_RAW_TEXT",
    "message": "raw_text must be a non-empty string.",
    "details": null,
    "request_id": "REQ-001"
  }
}
```

Use consistent HTTP statuses: `200` success, `201` new resource/lead created, `202` async batch accepted, `400` invalid request, `404` missing resource, `413` upload/payload too large, `429` rate limit, `500` unexpected internal error, `503` unavailable dependency/readiness. Once an accepted lead is safely persisted, downstream provider/enrichment failure should normally be represented in the lead result/trace rather than dropping the record with an unhelpful `500`.

### 14.7 Outbound webhook contract

Send structured lead JSON for `AUTO_QUALIFIED` and `APPROVED`. Include a stable event/delivery ID, event type (`lead.qualified` or `lead.approved`), schema version, canonical `lead_id`, final status, final extracted/reviewed fields and routing reason. Persist the exact payload snapshot used. Do not send on `NEEDS_REVIEW` or `REJECTED`.

---

## 15. Security and public evaluation mode

### 15.1 Public evaluation instance

The application is intentionally public to satisfy the PS. It is an evaluation environment, not a production multi-tenant deployment. The dashboard and `POST /api/ingest` do not require login. Lead/review operations are publicly usable for evaluator testing, with the configuration mutation exception in AD-29.

Use only synthetic/non-sensitive evaluation data. Do not store confidential real customer data or sensitive personal information in this public demo.

### 15.2 Required protection

- Keep LLM API keys, Supabase DB credentials and GitHub dispatch token on server/worker only.
- Never commit `.env` or secrets; commit only `.env.example` with placeholder names.
- Validate every request, source, CSV header/row and JSON payload.
- Enforce request body/upload size, CSV row count and rate limits.
- Escape user text in UI; never render submitted HTML as trusted markup.
- Protect CSV export against formula injection (e.g. cells beginning with `=`, `+`, `-`, `@`).
- Apply SSRF-safe HTTP handling to enrichment and webhooks.
- Restrict CORS to the deployed frontend origin where practicable; API remains publicly callable by external clients.
- Rate-limit public ingestion and expensive operations. Use bounded queue concurrency and provider call budgets.
- Avoid leaking raw secrets, internal stack traces or sensitive network details in public errors.
- Redact sensitive webhook URL query strings and response bodies in logs.
- Use least-privilege database and GitHub permissions.
- Provide explicit manual cleanup/reset for test data; no automatic data expiry during evaluation.

### 15.3 Webhook configuration authorization

Webhook settings mutation requires a separate operator secret, not user accounts. Use an operator-only UI field and a backend header (e.g. `X-Operator-Secret`); verify with constant-time comparison. Do not persist the secret in the database/browser. The secret bootstrap and how it is shared with the evaluator must be resolved before submission without putting it in the public README/repository.

### 15.4 Open-access trade-off

Because the evaluator-facing dashboard and review operations are open, another visitor may view or modify evaluation data. This is acceptable only for the dedicated demo instance with synthetic test data. It is not suitable for production customer records.

---

## 16. Observability and audit trace

Use structured application logs plus persistent Supabase events; no paid logging platform is required for MVP.

Every lead trace must expose the PS-required items:

- Raw input.
- Extracted JSON.
- Enrichment status codes and errors.
- Routing reason.
- Timestamps.
- Outbound webhook response status.

Also record stage transitions, `request_id`/correlation ID, `submission_id`, `lead_id`, `pipeline_run_id`, provider/model/attempt metadata, validation failures, retry/recovery decisions, reviewer changes, job attempts and webhook attempt IDs.

Logs and audit events must be structured, timestamped and redacted. The database audit trace is the durable source of truth; container stdout is operational logging only.

---

## 17. Testing strategy

Use four levels, with a repeatable dataset covering the PS sample and unseen-style cases.

### 17.1 Unit tests

- Request and LLM Pydantic schemas.
- Missing/null fields and `missing_fields` consistency.
- Triage rules for every PS condition and threshold boundary (`0.74`, `0.75`).
- Free-email classification.
- DNS/MX result interpretation.
- Duplicate normalization/fingerprint logic.
- Job transitions, lease expiry and idempotency.
- Webhook retryability classification.
- Review versioning and immutable original extraction.

### 17.2 Integration tests

- Gemini and Groq adapters with real credentials in controlled tests.
- Credential cooldown/quota classification and fallback sequence.
- Live DNS/MX checks.
- Live HTTP title/status check, timeout and redirect behavior.
- Supabase/PostgreSQL repositories and migrations.
- Queue claim/lease/recovery with concurrent worker simulation.
- Webhook delivery to a controlled test receiver, failed response and retry.

Mocks may be used for unit tests, but the deployed enrichment path must perform real live DNS/HTTP lookups as required by the PS.

### 17.3 End-to-end tests

- Manual lead -> extraction -> enrichment -> triage -> dashboard detail.
- Public `POST /api/ingest` -> PS response shape.
- 25–50 row CSV -> isolated row outcomes -> live SSE progress -> batch complete.
- `NEEDS_REVIEW` -> edit -> approve -> webhook delivery.
- `NEEDS_REVIEW` -> reject.
- `AUTO_QUALIFIED` -> outbound webhook.
- Webhook failure -> attempt history -> manual retry.
- Active filter -> CSV export.
- Duplicate submission from manual/CSV/API path -> one canonical lead, multiple submissions.

### 17.4 Failure and security tests

- Missing/empty/non-string `raw_text`.
- Missing CSV headers, malformed quoting, empty rows and bad source values.
- Spam, irrelevant/gibberish, support, incomplete and free-email leads.
- Malformed model JSON, missing fields, wrong types, provider timeout, quota exhaustion and fallback failure.
- Invalid/nonexistent domain, missing MX, website timeout, 4xx/5xx and redirects.
- Prompt-injection text in a lead.
- SSRF attempts to localhost/private/link-local/reserved IPs, redirect-to-private and DNS rebinding.
- Duplicate simultaneous submissions and duplicate job claims.
- Worker crash after claim / before completion; expired lease recovery.
- Webhook 4xx/429/5xx/timeout, duplicate delivery/retry and manual retry.
- SSE disconnect/reconnect/`Last-Event-ID` replay and missed-event snapshot.
- Public API abuse/rate limits, large payloads and CSV formula injection.

---

## 18. Deployment plan and $0 constraint

**Hard constraint:** Target monetary spend is exactly $0. Do not enable a paid tier, paid add-on, usage-based resource, auto-upgrade or trial that converts to paid. Do not enter/attach a payment method without the user's explicit approval. If a service requires a billing/payment step that violates this condition, stop and select another deployment option rather than proceeding.

### 18.1 Accepted/provisional topology

| Component | Planned service | Constraint |
|---|---|---|
| React/Vite frontend | Cloudflare Pages Free | Static assets only; do not add billable Pages Functions for this MVP |
| FastAPI public API/SSE | Render Free Web Service (Docker, US region), **conditional** (amended 2026-12-02, PC-01) | 512 MB RAM, 0.1 CPU; spins down after 15 minutes without traffic, about 1 minute to wake; ephemeral filesystem (all state lives in Supabase). Stop and report if any payment method is requested. |
| Background worker | GitHub Actions standard hosted runner | Public repo required; standard runner usage currently free/unlimited for public repos; runs are ephemeral, not an always-on worker |
| Database | Supabase Free PostgreSQL | 500 MB database, 5 GB egress, 1 GB file storage; free projects can pause after a week of low activity |

### 18.2 Critical API-host account gate (amended 2026-12-02)

**Amendment (PC-01, owner-approved 2026-12-02):** Koyeb's pricing FAQ requires a credit card for fraud prevention, so Koyeb is **not used**. The API is hosted on **Render Free Web Service**, strictly on condition that signup and deployment need no payment method. If Render shows any card, payment or paid-plan prompt, stop and report it to the owner. No fallback host is pre-approved, and Hugging Face Docker Spaces is explicitly excluded under the $0 constraint. Platform eligibility remains an open deployment gate (DG-1 in `IMPLEMENTATION_PLAN.md`) until it is verified on the real account. All deployed processes connect to Supabase through the shared Supavisor **session pooler**, because the Free direct connection is IPv6-only and Render and GitHub runners are IPv4-only.

*Original analysis, kept for history:* Koyeb currently documents that its Free Web Service is never charged, but its billing FAQ also says a valid payment method must remain associated with an account and describes card verification/charges when selecting paid plans. Therefore Koyeb is **not unconditional** under our strict zero-cost policy. Do not proceed if account creation or service setup requires adding a payment method that the user has not approved, or if the UI would select a paid plan. Use only the explicitly labelled `free` instance. [Koyeb pricing FAQ](https://www.koyeb.com/docs/faqs/pricing) · [Koyeb instance limits](https://www.koyeb.com/docs/reference/instances)

### 18.3 Provider limits to plan around

- Cloudflare Pages static asset requests are currently free/unlimited; free builds are limited (currently 500 builds/month and one concurrent build). The Vite app is static; API calls go to the Render API (amended AD-19). [Cloudflare Pages limits](https://developers.cloudflare.com/pages/platform/limits/) · [Pages pricing](https://developers.cloudflare.com/pages/functions/pricing/)
- *(Superseded by the PC-01 amendment: Koyeb is not used. Render Free spins down after 15 min idle and has about a 1 min cold start.)* Koyeb Free cannot host a Worker Service, has low CPU/RAM, scales to zero after one hour idle and is only available in Frankfurt/Washington, D.C. Expect cold starts and keep memory usage small. [Koyeb instance docs](https://www.koyeb.com/docs/reference/instances)
- GitHub standard hosted runners are currently free and unlimited for public repositories; verify plan/policy at deployment. [GitHub runner docs](https://docs.github.com/en/actions/how-tos/write-workflows/choose-where-workflows-run/choose-the-runner-for-a-job)
- Supabase Free currently includes 500 MB DB size, 5 GB egress and 1 GB file storage, and pauses projects after a week of low activity. It does not include automatic backups. Export/backup important evaluation data manually. [Supabase pricing](https://supabase.com/pricing) · [Project pausing](https://supabase.com/docs/guides/platform/free-project-pausing)
- Gemini/Groq free quotas are provider/model/account dependent and may change. Read current quota limits for the selected model(s), configure conservative rate limits and do not assume multiple keys yield independent quotas.

### 18.4 Deployment responsibilities

- Cloudflare Pages serves the production Vite build.
- Render Free (amended AD-19) runs one FastAPI API service; it handles REST, synchronous lead pipeline and SSE only.
- GitHub Actions runs the worker on demand via backend-triggered repository dispatch plus scheduled queue-drain recovery.
- Supabase stores all durable state. No job or batch state exists only in worker memory.
- API and worker use the same backend package/codebase and settings schema.
- Use separate secrets/config for API and GitHub Actions worker; never pass credentials in dispatch payloads.

### 18.5 Deployment acceptance checks

Before committing to a provider, verify the actual account can deploy the intended free service without a paid plan or unapproved billing instrument. Confirm frontend and backend remain publicly reachable after cold start, SSE works through the host, the backend stays within 512 MB/0.1 vCPU, worker dispatch works from the public repository, and Supabase stays within free limits. Keep manual fallback instructions for waking a scale-to-zero service and restoring a paused database.

---

## 19. Repository structure and engineering workflow

Suggested monorepo layout:

```text
chisquarex-lead-triage/
├── frontend/
│   ├── src/
│   ├── public/
│   └── package.json
├── backend/
│   ├── app/
│   │   ├── api/
│   │   ├── domain/
│   │   ├── orchestration/
│   │   ├── llm/
│   │   ├── enrichment/
│   │   ├── triage/
│   │   ├── jobs/
│   │   ├── webhooks/
│   │   ├── security/
│   │   ├── persistence/
│   │   └── observability/
│   ├── migrations/
│   ├── tests/
│   ├── pyproject.toml
│   └── Dockerfile
├── .github/
│   └── workflows/
│       └── queue-worker.yml
├── docs/
│   ├── PROJECT_BLUEPRINT.md
│   └── DECISIONS.md
├── README.md
├── .env.example
└── .gitignore
```

### 19.1 Git discipline

Commit progressively in coherent increments; do not make one final bulk commit. Example progression:

1. Repository skeleton, formatting/lint/test setup.
2. DB migrations and domain models.
3. API contracts and request validation.
4. LLM Gateway and extraction schema.
5. Enrichment and Secure HTTP Client.
6. Triage rules and tests.
7. Pipeline Orchestrator and audit events.
8. CSV batch/job queue/worker.
9. SSE progress/replay.
10. Human review/versioning.
11. Webhook delivery/retry.
12. Dashboard and CSV export.
13. Security/failure tests.
14. Deployment, README and final smoke tests.

### 19.2 Environment variables

`.env.example` may list variable names and safe placeholders, never actual secrets. Likely server-side variables:

- `SUPABASE_DATABASE_URL`
- `GEMINI_API_KEYS` (or indexed credential variables)
- `GEMINI_MODEL`
- `GROQ_API_KEY`
- `GROQ_MODEL`
- `GITHUB_DISPATCH_TOKEN`
- `GITHUB_OWNER`
- `GITHUB_REPOSITORY`
- `OPERATOR_SECRET`
- `FRONTEND_ORIGIN`
- `APP_ENV`
- `LOG_LEVEL`
- queue concurrency/rate-limit/retry settings

Worker-only secrets are stored in GitHub Actions repository secrets. The browser receives only the public API base URL. Do not put service-role keys, DB passwords, LLM keys, GitHub token or operator secret into `VITE_*` variables.

---

## 20. Submission deliverables

### 20.1 Live application URL

A deployed frontend URL and public backend URL. Both must be directly accessible, and the backend must expose `POST /api/ingest` without login/session cookies. The live app must remain available for evaluation, subject to free-tier cold-start/pausing limitations.

### 20.2 Public GitHub repository

- Public repository.
- Incremental commit history.
- Complete source and migrations.
- `README.md` with setup, architecture overview, deployment notes and a working `curl` example against the **live** `POST /api/ingest` endpoint.
- `.env.example`, no committed `.env` or secrets.

Example README command shape:

```bash
curl -X POST "https://YOUR-LIVE-API/api/ingest" \
  -H "Content-Type: application/json" \
  -d '{
    "source": "email",
    "raw_text": "Hi, I am Rohan from Acme Logistics (rohan@acmelogistics.io). We need invoice automation. Budget $8k."
  }'
```

Replace `YOUR-LIVE-API` only after deployment and verify the command against the live endpoint.

### 20.3 One-page `DECISIONS.md`

The submitted `DECISIONS.md` must be no more than one page and explain:

- Architecture and key trade-offs.
- CSV concurrency/rate-limit design.
- Deduplication strategy.
- LLM reliability/fallback design.
- API security/input hardening.
- One **real** bug/failure encountered and fixed during implementation, including root cause and fix.
- What would be hardened next with two additional weeks.

Do not fabricate a bug or claim a failure was fixed before it actually occurs. Capture real debugging notes during implementation, then write this file from evidence.

### 20.4 Evaluation weights

| Criterion | Weight |
|---|---:|
| End-to-end reliability and deployment | 20% |
| API orchestration and batch handling | 25% |
| Edge-case and error handling | 20% |
| Triage logic and observability | 15% |
| Engineering ownership and clarity | 20% |

Prioritize a reliable, complete workflow over visual polish or unrequested capabilities.

---

## 21. Implementation gates and unresolved details

The architecture is accepted, but these parameters must be made explicit before/during implementation. They are implementation choices, not reasons to redesign the product.

| Item | What must be finalized | Constraint |
|---|---|---|
| LLM model IDs | Exact Gemini and Groq model names available on the accounts | Must have free-tier access; validate response schema and current quotas |
| LLM retries | Maximum attempts, retryable error categories, key cooldown rules | Bounded; no quota evasion; Gemini before Groq |
| CSV limits | Max file bytes, max rows, max raw-text bytes per row | Must safely support 25–50 row evaluation batches |
| Concurrency | Worker drain size, max concurrent lead jobs, LLM/DNS/HTTP semaphores | Conservative free-tier limits; configuration-driven |
| Queue lease | Lease duration, heartbeat interval, max attempts | Recover worker crashes without duplicate work |
| Webhook retry | Backoff schedule, max attempts, timeout, terminal state | Retry transient failures only; manual retry remains available |
| Duplicate rules | Exact external-ID scope, collision handling and normalized hash implementation | Do not merge distinct inquiries based only on shared email |
| `contact info present` | Test interpretation for contact name/email | Initial interpretation: at least one usable `contact_name` or `email`; do not silently require both |
| Enrichment null semantics | Confirm nullable meaning for checks not applicable | Do not report an unattempted check as a verified negative |
| Operator secret | Bootstrap and evaluator access mechanism | Do not publish secret in repo/README or store in browser/DB |
| Worker dispatch | Fine-grained GitHub token or GitHub App, rate limiting and scheduled fallback | Single-repo scope; no raw leads in dispatch payload |
| API host eligibility (Render Free, amended AD-19; DG-1) | Confirm account signup/service creation does not violate $0/payment-method constraint | Stop if payment/paid tier is required without explicit approval |
| API compatibility | Exact OpenAPI response models and webhook payload schema | Preserve all PS fields and use additive extensions only |
| Public data exposure | Demonstration data and public review behavior | Synthetic/non-sensitive records only |

No exact numerical retry/concurrency values were set in the discussion or PS. Choose and test conservative values during implementation; document the final values in `DECISIONS.md`.

---

## 22. Accepted decision register

The following are decisions explicitly accepted in the discussion and must not be silently changed by implementation.

| ID | Accepted decision |
|---|---|
| AD-01 | Hybrid processing: single/manual/API lead synchronously; CSV batch asynchronously; same shared processing logic. |
| AD-02 | Central Pipeline Orchestrator inside a modular monolithic backend. |
| AD-03 | Gemini primary with multiple configured credentials where quota rules permit; Groq fallback after Gemini is unavailable/exhausted; safe review fallback if both fail. |
| AD-04 | Supabase Free PostgreSQL as the managed persistent database; backend-only access; no frontend privileged keys or mandatory Supabase Auth. |
| AD-05 | PostgreSQL-backed durable job queue; separate background worker; no Redis for MVP. |
| AD-06 | JavaScript frontend and Python backend using FastAPI. |
| AD-07 | React + Vite frontend. |
| AD-08 | SSE for live CSV batch progress, with persisted events, IDs, replay, heartbeats and reconnect handling. |
| AD-09 | Independent Email & Domain Intelligence and Website Intelligence modules, run concurrently with bounded timeouts. |
| AD-10 | Duplicate submission is preserved as a new submission linked to the existing canonical lead; do not automatically repeat costly processing. |
| AD-11 | Durable webhook delivery job, prompt attempt, bounded retry worker and manual retry; delivery failure does not change lead status. |
| AD-12 | Versioned human review; preserve AI extraction and store reviewed edits separately; webhook uses final approved data. |
| AD-13 | Triage rules must follow the PS exactly; no custom lead score or thresholds. |
| AD-14 | Separate lead, processing and webhook status dimensions. |
| AD-15 | Modular relational PostgreSQL schema; use JSONB selectively for variable payloads. |
| AD-16 | Public evaluation instance, no mandatory login; backend abuse/security controls; synthetic evaluation data. |
| AD-17 | Unit, integration, end-to-end and failure/security testing, with repeatable sample dataset. |
| AD-18 | Separate API and worker processes/services sharing the same backend codebase and Supabase job store. |
| AD-19 | $0 spend is a hard constraint; planned Cloudflare Pages + conditional **Render Free** API (amended 2026-12-02 by PC-01; originally Koyeb Free, which requires a card) + GitHub Actions public-repo worker + Supabase Free via the session pooler. Do not proceed with any paid tier or unapproved billing method; stop and report if a payment method is requested. |
| AD-20 | Formal API contracts grouped by ingestion, batch/SSE, leads, review, webhooks, export and health; stable `lead_id`, distinct `submission_id`, FastAPI OpenAPI source of truth and standardized errors. |
| AD-21 | Preserve historical versions of extraction and enrichment for every intentional pipeline run; never overwrite earlier results. |
| AD-22 | Retain evaluation data through the evaluation period; no automatic deletion; provide explicit manual cleanup/reset. |
| AD-23 | Classified failure handling: transient/permanent/recoverable-manual; bounded, idempotent and audited retries. |
| AD-24 | Hybrid recovery: resume from failed stage when prior outputs are valid; re-run earlier stages only when necessary or explicitly requested. |
| AD-25 | Confidence handling follows PS: use LLM `confidence_score` and the `>= 0.75` rule; no separate confidence model. |
| AD-26 | Parse and strictly validate all model output; bounded retry/provider fallback; safe `NEEDS_REVIEW` fallback without dropping the lead. |
| AD-27 | Treat lead text as untrusted; resist prompt injection; model never owns final routing; backend validation/triage are authoritative. |
| AD-28 | Reusable Secure HTTP Client with separate enrichment/webhook policies and SSRF protections, redirect validation, timeouts and response limits. |
| AD-29 | Public application, but webhook destination changes require a separate operator secret; no conventional login. |
| AD-30 | Structured logs plus persistent Supabase audit events; lead trace includes every PS-required field and relevant retry/review/delivery history. |
| PD-01 | Dashboard sections: Overview, Lead Management, Lead Intake and Settings; webhook configuration lives in Settings. |

---

### 22.1 Amendment log

| Date | Change | Authority |
|---|---|---|
| 2026-12-02 | AD-19: the API host changes from Koyeb Free to Render Free, conditional on no payment method. HF Docker Spaces is excluded as a fallback. | Owner approval of PC-01 |
| 2026-12-02 | §13.3 refinement: the worker is triggered with `workflow_dispatch` using a repository-scoped fine-grained token with **Actions: write** only, and no Contents: write. | Owner approval of PC-03 |
| 2026-12-02 | §4.4 refinement within AD-11: the API makes the first webhook attempt after the delivery transaction commits, while the durable job, lease, worker recovery and retries are kept. | Owner approval of PC-02 |
| 2026-12-02 | AD-03 clarification: one Gemini credential per project by default; never several keys from one project to get around a shared quota. | Owner approval of PC-04 |

All other accepted decisions (AD-01 to AD-18, AD-20 to AD-30, PD-01) are unchanged. Implementation parameters, interpretations and owner decisions are recorded in `IMPLEMENTATION_PLAN.md` (§3–§5, §20, §22).

---

## 23. Source alignment and precedence

When requirements conflict or an implementation idea expands scope, use this precedence:

1. ChiSquareX Problem Statement for mandatory functionality, field names, triage rules, open access, deployment and submission requirements.
2. Accepted decisions AD-01–AD-30 and PD-01 in this blueprint for design choices where the PS leaves room.
3. Implementation details selected to satisfy the above with the fewest reliable components.

Key PS locations:

- Page 1: objective, three ingestion methods and invalid `raw_text` behavior.
- Page 2: required response shape, strict LLM validation, no hallucination and live enrichment.
- Page 3: deterministic triage, review actions, outbound webhook, audit trace, persistence/export and no-login requirement.
- Page 4: four engineering decisions (CSV concurrency/rate limits, deduplication, LLM reliability, security/input hardening), free-tier deployment and sample inputs.
- Page 5: submission checklist and evaluation rubric.

The accompanying email adds the explicit deadline: **Thursday, 3 December 2026, EOD**. The PDF lists an indicative timeframe of 3–4 days. Treat the email deadline as the submission deadline.

---

## 24. Readiness statement

This document is the accepted product and architecture baseline for implementation. It contains the complete PS-aligned MVP, accepted decisions, interface map, data responsibilities, workflows, security controls, testing approach and deployment topology.

Before Claude Code implementation begins, first resolve the implementation gates in Section 21—especially free-host eligibility/payment requirements, operator-secret sharing, exact retry/concurrency limits and the OpenAPI payload schemas. Then instruct Claude Code to implement in small milestones, keep this file as the source of truth, and update it only through explicit agreed decisions.

**Do not silently broaden scope, replace accepted decisions, use paid infrastructure, invent verification outcomes, or fabricate implementation/test results.**
