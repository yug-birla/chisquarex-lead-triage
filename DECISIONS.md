# DECISIONS

**Architecture.** React (Vite) dashboard → FastAPI API → PostgreSQL (Supabase). Single leads run
inline in the API within a 30 s budget (LLM extraction → live DNS/MX + HTTP enrichment →
deterministic triage in code). CSV rows and webhook deliveries are durable jobs in a Postgres
queue (`FOR UPDATE SKIP LOCKED`, leases, checkpoints). A worker drains them; in production it is
a GitHub Actions job dispatched on upload. The API runs as a least-privilege role: no
BYPASSRLS, owns nothing, and the 8 history tables are append-only. Open evaluation access uses
one server-chosen evaluation workspace under the same row-level security as signed-in tenants.

**1. CSV concurrency and rate limits.** Uploads are validated before anything is queued:
1 MiB, required headers, at most 200 rows, 5 uploads per 10 min per IP. Each valid row becomes
its own job, so one failure never aborts the file. The worker runs 4 lead jobs at a time. LLM
calls share a token bucket per provider (Gemini 8 rpm, about 80 % of the observed free quota;
Groq 20 rpm). DNS/HTTP checks have per-request timeouts (DNS 1 s per nameserver, 3 s total).
Malformed rows are stored as `INVALID` with a reason (`MALFORMED_ROW`, `INVALID_SOURCE`, …).
Per-row status and batch counters stream over SSE, so partial failure is visible row by row.

**2. Deduplication.** Fingerprint = SHA-256 of the message after NFC, whitespace collapse and
case-folding; punctuation and word order are kept, so two inquiries never merge just because
they share an email. `UNIQUE (workspace_id, fingerprint)` makes the database the arbiter. A
repeat from the form, CSV or webhook is stored as a new `submission` linked to the canonical
lead (`duplicate: true`, 200) and is not re-extracted. Dedup is per workspace, so a duplicate
can never resolve to another tenant's lead.

**3. LLM reliability.** Order: Gemini → Groq → a schema-valid FALLBACK. Each provider gets at
most 2 attempts (one repair prompt for malformed JSON, or one transient retry), 15 s per call,
within the overall budget. Every response is parsed and validated with Pydantic and normalized
in code: missing values become `null` and are listed in `missing_fields`, and invalid emails
are nulled. If everything fails, the lead is kept with outcome `FALLBACK` and routed to
`NEEDS_REVIEW`. Leads are never dropped, and the LLM never sets the final status.

**4. API security and input hardening.** Keys live only on the server; the browser receives the
API URL and, in the SaaS build, the Supabase publishable key. Settings errors never echo input
values. Body limits (64 KiB JSON, 1 MiB CSV), strict schemas (400 on a missing, empty or
non-string `raw_text`), per-IP and global rate limits. All outbound HTTP (enrichment and
webhooks) goes through one Secure HTTP Client. It allows only http/https on standard ports, and
it re-resolves DNS and rejects private, loopback, link-local and metadata addresses on every
redirect hop. It also caps total time and response size. Webhook URLs are validated when they
are saved and again when they are delivered.

**A real bug fixed.** Ten identical submissions in parallel deadlocked (`DeadlockDetected` on
`leads`). Each request that lost the `ON CONFLICT (fingerprint)` race inserted its submission
first; the foreign key takes a KEY SHARE lock on the lead. Each then tried `SELECT … FOR UPDATE`
on that same lead, which is a lock upgrade. A CSV with repeated rows or a client retry storm
would have failed intake. Fix: lock the canonical lead `FOR UPDATE` right after identifying it,
before inserting the submission, so every transaction takes locks in the same order. Covered by
a concurrency regression test.

**With two more weeks.** Persist rate limits and SSE stream tickets outside process memory so
the API can scale beyond one instance. Add provider-side cost and quota telemetry with alerts.
Add webhook payload signing (HMAC) and per-destination circuit breakers. Add an end-to-end
browser test suite against the deployed URLs. Back up the database on a schedule and test
restores.
