# DECISIONS

**Architecture.** React (Vite, Cloudflare Pages) → FastAPI (Docker on Render) → PostgreSQL
(Supabase). A single lead runs inline within a 30 s budget: LLM extraction (Gemini → Groq),
then live DNS/MX and website enrichment, then deterministic triage in code. CSV rows and
webhook deliveries are durable jobs in a Postgres queue (`FOR UPDATE SKIP LOCKED`, leases,
checkpoints). A GitHub Actions worker, dispatched on upload, drains them. The API connects as a
least-privilege role (no BYPASSRLS, owns nothing; the 8 history tables are append-only). Public
evaluation traffic uses one server-chosen workspace under the same row-level security as
signed-in tenants.

**Key trade-offs.**
- *Postgres queue instead of Redis/SQS.* No extra free-tier service, and jobs commit atomically
  with the data they create. The cost is polling and a single queue database.
- *Worker on GitHub Actions instead of an always-on process.* It costs $0, but a CSV starts a
  few seconds late while the runner boots.
- *Single leads processed inline instead of queued.* The caller gets the full result in one
  response, as the API contract requires. The cost is a 30 s budget and a cap on concurrent
  inline runs (429 beyond it).
- *Deterministic rules, not the LLM, set the status.* Routing is predictable and testable.
  The LLM only extracts fields.
- *One API instance.* Rate limits and SSE tickets live in memory, which is simple but does not
  scale horizontally yet.

**CSV concurrency and rate limits.** Uploads are validated before anything is queued: 1 MiB,
required headers, at most 200 rows, 5 uploads per 10 min per IP. Each row is its own job, so
one bad row never aborts the file. The worker runs 4 lead jobs at a time. Each LLM provider has
a shared token bucket (Gemini 8 rpm, about 80 % of the free quota; Groq 20 rpm). Per-row status
and batch counters stream over SSE.

**Deduplication.** The fingerprint is a SHA-256 of the message after NFC normalization,
whitespace collapse and case-folding. `UNIQUE (workspace_id, fingerprint)` makes the database
the arbiter. A repeat becomes a new `submission` linked to the canonical lead (`duplicate: true`,
HTTP 200) and is not re-extracted. Dedup is per workspace, so it can never leak another
tenant's lead.

**Failure modes handled.**
- *Malformed LLM JSON or a provider outage.* Each provider gets at most 2 attempts (one repair
  prompt or one transient retry, 15 s each), then Groq. If both fail, a schema-valid `FALLBACK`
  routes the lead to `NEEDS_REVIEW`. Leads are never dropped.
- *Missing or invalid fields.* Pydantic validation plus normalization in code: missing values
  become `null` and are listed in `missing_fields`; invalid emails are nulled.
- *DNS or website down or slow.* Strict timeouts (DNS 1 s per nameserver, 3 s total; bounded
  HTTP). Errors are recorded in `enrichment_errors` and the pipeline still completes.
- *Bad input.* 400 for a missing, empty or non-string `raw_text`; 413 for oversized bodies;
  malformed CSV rows are stored as `INVALID` with a reason.
- *Webhook failure.* Every attempt is logged, retried with backoff by the queue, and can be
  retried manually.
- *Worker crash mid-job.* The lease expires and another worker resumes from the checkpoint.
- *SSRF via website or webhook URLs.* One Secure HTTP Client allows only http/https on standard
  ports. It re-resolves DNS on every redirect hop, blocks private, loopback, link-local and
  metadata addresses, and caps time and response size.

**API security.** Keys stay on the server. The evaluation bundle contains no auth code and no
Supabase values. CORS uses an exact-origin allowlist (https only in production). Body limits,
strict schemas, and per-IP and global rate limits apply. Settings errors never echo input
values.

**A real bug fixed.** Ten identical submissions in parallel deadlocked on `leads`. Each request
that lost the `ON CONFLICT (fingerprint)` race inserted its submission first: the foreign key
takes a KEY SHARE lock on the lead. It then ran `SELECT … FOR UPDATE` on that same lead, which
is a lock upgrade. Fix: lock the canonical lead `FOR UPDATE` right after identifying it, before
inserting the submission, so every transaction takes locks in the same order. A concurrency
regression test covers it.

**What I would harden next.**
- Move rate limits and SSE tickets to shared storage so the API scales past one instance.
- Sign webhook payloads (HMAC) and add per-destination circuit breakers.
- Add LLM cost and quota telemetry with alerts.
- Run end-to-end browser tests against the deployed URLs.
- Schedule database backups and test restores.
