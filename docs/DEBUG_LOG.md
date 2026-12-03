# Debug log

Real failures found during implementation, recorded as they happen. `DECISIONS.md` picks its "real bug" from this log only, so every entry must describe something that actually happened.

Format: `## YYYY-MM-DD HH:MM IST — title`, followed by **Symptom**, **Root cause**, **Fix** and **Evidence** (the test or commit).

---

## 2026-12-02 14:45 IST — Invalid extracted email crashed the domain guard

- **Symptom:** `test_invalid_email_syntax_is_nulled` raised `IndexError: list index out of range` in `normalize_extraction` when the model returned `email: "rohan at acmelogistics"`.
- **Root cause:** After email syntax validation failed, the code recorded an `EMAIL_INVALID_SYNTAX` normalization but did not reset the local `email` variable. The company-domain guard then ran `email.rsplit("@", 1)[1]` on the invalid string, which contains no `@`. In production, malformed model output for the email field would have crashed the pipeline instead of degrading to `email = null`.
- **Fix:** Set `email = None` in the invalid-syntax branch, so the recorded normalization and the value that is actually used always agree.
- **Evidence:** `backend/tests/unit/test_extraction.py::test_invalid_email_syntax_is_nulled` (fails before the fix, passes after it).

## 2026-12-02 14:58 IST — Invalid production config would have printed the operator secret

- **Symptom:** `test_secrets_never_appear_in_repr_or_errors` failed: with a too-short `OPERATOR_SECRET`, the `ValidationError` text contained the secret's raw value.
- **Root cause:** Pydantic includes `input_value` (the whole raw settings input, before `SecretStr` wrapping) in validation error messages for model-level validators. On a misconfigured deploy, the startup traceback in the Render or GitHub Actions logs would have exposed `OPERATOR_SECRET`, the database URL password or LLM keys.
- **Fix:** Set `hide_input_in_errors=True` on the `Settings` model config. Error messages still name the failing setting but no longer echo any input.
- **Evidence:** `backend/tests/unit/test_config.py::test_secrets_never_appear_in_repr_or_errors` (fails before the fix, passes after it).

## 2026-12-02 15:14 IST — Config test passed locally but failed in GitHub Actions CI

- **Symptom:** The first GitHub Actions run (`f67e53f`) failed at `pytest`. Reproduced under `python:3.12-slim` with CI's environment: `test_dev_defaults_need_no_secrets` asserted `app_env == "dev"` but got `"test"`.
- **Root cause:** `Settings` reads the process environment. The CI workflow sets `APP_ENV=test` for the integration database, so the "defaults" test was really testing the runner's environment. Locally the variable was unset, which hid the problem.
- **Fix:** An autouse fixture in `tests/unit/test_config.py` removes every `Settings` field's environment variable, so config tests are hermetic.
- **Evidence:** Same suite under Python 3.12 with `APP_ENV=test`: 193 passed.

## 2026-12-02 15:20 IST — LLM retry backoff could overrun the extraction budget

- **Symptom:** `test_budget_is_never_exceeded` measured 29 s of simulated time against a 20 s budget.
- **Root cause:** There were two contributors. (1) The test's fake provider ignored the per-call `timeout_s`, which the real transport enforces; that part is a test artifact. (2) A genuine gateway flaw: after a TIMEOUT, NETWORK_ERROR or PROVIDER_ERROR, the gateway slept its ~1 s backoff without checking the remaining budget. A sync `/api/ingest` request could therefore overrun its 30 s budget before falling back.
- **Fix:** Skip the backoff (and let the budget check route to the next provider or the fallback) unless at least `MIN_USEFUL_CALL_S` would remain after sleeping. The fake provider now honours `timeout_s`, like the real transport.
- **Evidence:** `backend/tests/unit/test_llm_gateway.py::test_budget_is_never_exceeded`.

## 2026-12-02 15:45 IST — Outbound HTTP bodies were truncated after the first network chunk

- **Symptom:** During live M5 verification, `gemini-3.5-flash-lite` intermittently returned "non-JSON success body" on HTTP 200, so every affected lead wasted one LLM call. A plain `aiohttp` reproduction with `await response.read()` always produced complete, valid JSON.
- **Root cause:** Both the LLM transport and the Secure HTTP Client read bodies with `response.content.read(limit + 1)`. `StreamReader.read(n)` returns as soon as *any* bytes are buffered, not after n bytes or EOF. Responses that arrive in several TCP chunks were cut off after the first chunk. The same bug could drop website `<title>`s and truncate webhook response excerpts.
- **Fix:** A shared `read_capped()` (`app/security/http_read.py`) loops until EOF or the size cap. Both clients use it.
- **Evidence:** `tests/unit/test_http_client.py::test_multi_chunk_body_is_read_completely` and `::test_llm_transport_reads_multi_chunk_json_completely` stream bodies in delayed chunks. Both fail with the old code (verified by stashing the fix) and pass with the new one. A live re-probe gave 4/4 first-call successes.

## 2026-12-02 15:45 IST — Slow first nameserver made legitimate email domains "unknown"

- **Symptom:** The live test `test_live_mx_for_real_mail_domain` (google.com) failed once with `DNS_LOOKUP_FAILED` after exactly 3.0 s, having passed earlier. A repeat showed `freightpulse.com` as ERROR on one run and NEGATIVE on the next.
- **Root cause:** The development machine's system resolvers (router plus ISP) sometimes stall on uncached names. dnspython's default per-nameserver timeout (2 s) inside our 3 s lifetime left almost no time for a second server. An "unknown" DNS result is correctly never treated as verified, but it pushes otherwise-qualifying leads into review.
- **Fix:** Per-nameserver timeout of 1 s within the 3 s lifetime, and an optional `DNS_NAMESERVERS` setting. Lookups remain live; nothing is mocked.
- **Evidence:** 11 lookups per resolver set: system resolvers gave 1/11 unknown (max 3001 ms); `1.1.1.1,8.8.8.8` gave 0/11 unknown (max 758 ms). The recommended deployment setting is `DNS_NAMESERVERS=1.1.1.1,8.8.8.8`.

## 2026-12-02 15:54 IST — Deadlock when identical leads arrive concurrently

- **Symptom:** `test_concurrent_identical_submissions_create_one_lead` (10 identical submissions in parallel) failed with `psycopg.errors.DeadlockDetected ... while locking tuple in relation "leads"`.
- **Root cause:** Every submission that lost the `ON CONFLICT (fingerprint)` race inserted its `submissions` row first. The foreign key implicitly takes a `FOR KEY SHARE` lock on the canonical lead row. Each transaction *then* ran `SELECT ... FOR UPDATE` on that lead. Two transactions both holding the share lock and each waiting to upgrade is a classic lock-upgrade deadlock. In production, a duplicate burst (a CSV with repeated rows, or a client retry storm) would have failed intake with a 500 or a failed job.
- **Fix:** Take `FOR UPDATE` on the canonical lead immediately after identifying it, before inserting the submission, so the lock order is the same for every transaction and no upgrade happens.
- **Evidence:** The concurrency test fails before the fix and passes 5/5 consecutive runs after it (1 lead, 10 submissions, exactly 1 pipeline run).

## 2026-12-03 IST — Cancelled worker left its job tasks running (found in review before the M9 tests ran)

- **Symptom:** Design review of `Worker.run()`: when the run task is cancelled from outside, as `test_killed_worker_mid_job_is_recovered_without_duplicates` does, `_drain` never runs. The job tasks it spawned would keep running in the same process, and their lease heartbeats would keep renewing the lease that recovery is waiting for.
- **Root cause:** In-flight jobs are independent `asyncio` tasks. Cancelling the parent does not cancel them.
- **Fix:** `Worker.run()` catches `CancelledError`, cancels every in-flight job task, then re-raises. Leases then expire normally and the next run resumes from checkpoints. Completion is also fenced on `attempt_count`, so even a straggler from the same owner cannot complete a reclaimed job.
- **Evidence:** `tests/integration/test_worker.py::test_killed_worker_mid_job_is_recovered_without_duplicates` and `::test_attempt_fencing_blocks_the_same_owner_after_it_reclaimed_its_own_job`, stable over 3 consecutive runs.

## 2026-12-03 IST — Lead status hidden on phones in the overview table

- **Symptom:** M9 visual QA at 390 px: the Overview "Recent leads" table showed Lead and Contact, and pushed Status (the routing outcome) off-screen inside the horizontal table scroller.
- **Root cause:** The five desktop columns with 16 px cell padding exceed the phone panel width.
- **Fix:** On screens up to 600 px wide, hide Contact and Intent (`.hide-sm`) and use 8 px cell padding. Lead, Status and Received now fit without scrolling. The full list is still available under Lead Management.
- **Evidence:** Playwright at 390 px: table `scrollWidth` 294 = `clientWidth` 294, page `scrollWidth` = viewport. Screenshot `.playwright-mcp/m9/m9-after-overview-390.png`.

## 2026-12-03 IST — CSV format table clipped and row results hidden on phones (M10 visual QA)

- **Symptom:** At 1440 px the "CSV format" side panel's three-column table was clipped (the Rules column was cut off). At 390 px the batch row table was 452 px wide inside a 277 px scroller, so the Result column (lead link, routing status, row error) was off-screen.
- **Root cause:** A table was used in a narrow side column. The four-column row table has no phone layout.
- **Fix:** The column reference is now a stacked list with Required/Optional tags. Below 600 px each batch row is shown as a card (row number, message and status on the first line; result and error underneath).
- **Evidence:** Playwright at 390 px: `.batch-rows` scrollWidth 277 = clientWidth 277; page scrollWidth equals the viewport. Screenshots in `.playwright-mcp/m10/`.

## 2026-12-03 IST — Local launch pointed at an unmigrated Supabase database

- **Symptom:** The local worker exited with `relation "app.worker_runs" does not exist`. `/api/ready` reported `migrations: pending 0001`.
- **Root cause:** `.env`'s `DATABASE_URL` is the Supabase direct host, which has never been migrated (DG-2 is still blocked). The first launch used it by default. Only a readiness `SELECT` and one INSERT ran, and the INSERT failed, so nothing was written to Supabase.
- **Fix:** Local servers and the worker run with `DATABASE_URL` overridden to the local `lead_triage_dev` database, as M8/M9 did. Supabase was not migrated, reset or modified.

## 2026-12-03 IST — SSE stream slot leaked when the client left before the first byte (M11 issue, fixed in M12)

- **Symptom:** Review of the M11 slot lifecycle. `GET /api/batches/{id}/events` took an in-memory stream slot (3 per IP, 20 in total) in the endpoint, but released it only in the stream generator's `finally`.
- **Root cause:** An async generator's `finally` runs only if the generator has started. When the client was already gone and Starlette's first `send` (the response headers) failed, or when setup failed after the slot was taken, the generator never started. The slot was never returned, and after 3 such events one IP was locked out of progress streams until the API restarted.
- **Fix:** `StreamSlots.lease()` returns a `SlotLease` whose `release()` is idempotent. It is released by the generator's `finally`, by a `StreamingResponse` subclass's `__call__` `finally` (which also closes the generator), and by an `except BaseException` around the setup code that runs after the slot is acquired.
- **Evidence:** `tests/integration/test_batch_events.py::test_slot_released_when_client_left_before_headers_were_sent` and `::test_slot_released_when_setup_fails_after_acquire` fail against the pre-fix endpoint (verified by stashing the fix) and pass with it. Also covered: an immediate disconnect before the first event, a stream that raises, and idempotent release. The other 19 SSE tests are unchanged and pass.

## 2026-12-03 IST — Lock-order deadlock between a stale and a new webhook attempt (found in review before the tests ran)

- **Symptom:** Design review of `WebhookDeliveryService._record`. The first draft inserted the `webhook_attempts` row (an FK insert takes a KEY SHARE lock on the delivery) **before** locking the job. `_reserve` locks the job and then the delivery `FOR UPDATE`.
- **Root cause:** Opposite lock order. A stale owner recording its result while a new owner reserves the next attempt would each hold one lock and wait for the other, and PostgreSQL would abort one of them with a deadlock.
- **Fix:** `_record` now locks job → delivery (same order as `_reserve`) before appending the attempt row.
- **Evidence:** `tests/integration/test_webhooks.py::test_stale_worker_cannot_overwrite_a_newer_result` runs exactly this interleaving: the lease is stolen while the first owner's request is in flight. Result: the thief's 200 stands, the stale owner's 500 is recorded as history, and the delivery, lead and job are untouched.

## 2026-12-03 IST — Existing tests encoded "a qualified lead's delivery stays PENDING" (M12 semantics change)

- **Symptom:** After the M12 wiring, 6 pre-M12 tests failed (`test_ingest`, 4 in `test_leads_api`, and `test_batches::test_fifty_row_mixed_file` once). They asserted that the AUTO_QUALIFIED lead's delivery stays `PENDING` with its job `QUEUED`.
- **Root cause:** Not a regression. Before M12 nothing could attempt a delivery. With PC-02 the API now makes attempt 1 right after the response. In those test databases no destination is configured, which is non-retryable (plan §5.5), so the delivery correctly becomes `FAILED / WEBHOOK_NOT_CONFIGURED` and the lead's `lead_status` stays `AUTO_QUALIFIED`.
- **Fix:** The assertions now check the real M12 outcome: one attempt `WEBHOOK_NOT_CONFIGURED`, delivery and job `FAILED`, `lead_status` unchanged, overview `webhook.failed = 1`, and the trace timeline shows "created" followed by a failed attempt (never "delivered"). `test_fifty_row_mixed_file` uses a worker without a webhook handler, so it never touches deliveries; it passed in isolation and in the next two full runs, so its single failure is recorded as an unexplained one-off.
- **Evidence:** Full backend suite 632 → 633 passed after the change.

## 2026-12-03 IST — Toggling webhook delivery forced the operator to re-type the secret URL (M12 UI review)

- **Symptom:** `PUT /api/settings/webhook` required `url`, and the API never returns the full URL (it is redacted, because Discord and Slack URLs carry their token in the path). Disabling delivery would therefore have required pasting the destination again.
- **Fix:** Omitting `url` keeps the saved destination; `null` still removes it. The UI sends only `{enabled}` when the URL field is empty.
- **Evidence:** `test_put_without_url_keeps_the_saved_destination`; Vitest "toggles delivery without resending the destination URL".

## 2026-12-03 IST — Change-preview field name broke mid-word on phones (M13 visual QA)

- **Symptom:** At 390 px the diff table's first column rendered "Emai / l".
- **Root cause:** The diff table's `overflow-wrap: anywhere` (needed for long emails/URLs) also applied to the short field-name column.
- **Fix:** `.diff-table td:first-child { white-space: nowrap; overflow-wrap: normal; }`.
- **Evidence:** 390 px screenshot of the review panel after the fix.

## 2026-12-03 IST — Intermittent failure in an existing frontend test (observed during M13, unresolved)

- **Symptom:** `LeadManagementPage.test.jsx › renders the server page of leads with meaningful columns` failed in 2 of 7 full `vitest run`s and passed in the others; the assertion message was not captured in the failing runs.
- **Status:** Not reproduced on demand. The M13 changes to that page only add a branch for `status=NEEDS_REVIEW`, which this test does not use. Suspected timing under parallel load (default 1 s `findBy` timeout); recorded rather than masked.

## 2026-12-03 IST — Full backend run with the whole `.env` exported gave false failures (M13 process note)

- **Symptom:** 5 failures + 2 errors (dispatch active, `/api/ready` checks, prod settings, missing `caplog`).
- **Root cause:** Running pytest with every `.env` variable exported (and `-p no:logging`) leaks real settings into `Settings(_env_file=None)`. Not a code defect.
- **Fix:** Export only `TEST_DATABASE_URL`. Result: 667 passed.

## 2026-12-03 IST — RESOLVED: intermittent first-test timeout in frontend page suites (M14)

Resolves "Intermittent failure in an existing frontend test (observed during M13, unresolved)" above.
- **Symptom:** `LeadManagementPage.test.jsx › renders the server page of leads with meaningful columns` intermittently failed with `Unable to find role="link" and name "LD-7C1F2A"`; the DOM at failure still showed the "Loading leads" skeleton.
- **Reproduction:** 8 sequential full runs: 0 failures. 3 full suites in parallel × 3 rounds: 1/9 failed. Page suites 4 in parallel × 5 rounds: 2/20 failed — once this test, once `BulkUpload.test.jsx › uploads as multipart…`. Both are **the first test of their file**.
- **Root cause (test, not application):** The app issues one fetch and renders deterministically; the mock resolves immediately. The first test of each file absorbs one-time costs inside its 1 s `findBy*` window: the cold first render (~130 ms) and Testing Library's first `ByRole` query (measured ~153 ms cold vs ~7 ms warm: ARIA role tables, accessible-name and visibility computation in jsdom). Under CPU contention those multiply past 1 s. Verbose timings confirmed it: first test per file 620–710 ms unloaded, later tests well under 100 ms.
- **Fix:** `src/test-setup.js` runs a representative set of role queries on a throw-away DOM once per test file, so the library initialization is paid in setup instead of in a test's timed window. No retries, skipped assertions, sleeps or timeout increases. The first test dropped from 633 ms to 372 ms unloaded (the rest is the cold first render, which legitimately belongs to the test).
- **Evidence after the fix:** 3-parallel full suites × 5 rounds: 15/15 passed (0 failures, previously 1/9). 10/10 sequential full runs. 10/10 targeted runs of `LeadManagementPage.test.jsx`. 4-parallel page suites × 5: no first-test failures; 2/20 runs hit the 5 s whole-test timeout in the two heaviest `Review.test.jsx` tests (≈430 ms unloaded). That is 4× oversubscription of 16 cores (>10× slowdown), a synthetic stress level, not the reported flake; warm queries on that page cost 1–23 ms, so no slow query or hang was found. Recorded, not masked.

## 2026-12-03 IST — review_versions append-only test checked metadata only; runtime role finding (M14)

- **Symptom:** The M13 test read `information_schema.role_table_grants` and asserted only `if grants:` — it would pass vacuously if `app_backend` were missing, and never exercised a denied write.
- **Investigation:** Migration 0001 creates `app_backend` (NOLOGIN, not superuser, no BYPASSRLS) and grants only SELECT/INSERT on the 8 append-only tables. The test DB connection is `postgres` (superuser), which can `SET ROLE app_backend`.
- **Fix:** New test runs the real M13 approval transaction under `SET LOCAL ROLE app_backend` (asserting `current_user = 'app_backend'`), then asserts `InsufficientPrivilege` for UPDATE and DELETE on all 8 append-only tables, and fails (never skips) if the role is missing or privileged. Negative control on `lead_triage_test`: the same UPDATE is DENIED as migrated, ALLOWED after a temporary `GRANT UPDATE`, DENIED after `REVOKE` (grant left revoked).
- **Remaining blocker (not fixed in code):** the protection only applies to connections running as `app_backend`. The local API (`lead_triage_dev`) and the currently configured Supabase `DATABASE_URL` both connect as `postgres` (superuser/owner), which bypasses grants and RLS. Before deployment the operator must create a login role that is a member of `app_backend` (or set the connection's role to it) and use that in `DATABASE_URL`; migrations keep running as the owner. Not performed: it requires owner action on Supabase, which is out of scope.

## 2026-12-03 IST — runtime connected as postgres; readiness unusable for non-owner roles (M14.1)

- **Symptom:** M14 found the API and the configured Supabase `DATABASE_URL` connect as `postgres` (owner, superuser locally, BYPASSRLS on Supabase), bypassing the `app_backend` grants and RLS that make history append-only.
- **Investigation:** `app_backend` is deliberately NOLOGIN (0001 comment, M14 test). Nothing in code checked the connection identity. A local restricted login exposed a second gap: `/api/ready` reads `app.schema_migrations`, which `app_backend` could not SELECT, so a restricted runtime could never be ready.
- **Fix:** Operator-created LOGIN `app_runtime` (INHERIT, member of `app_backend` only, owns nothing). New migration 0002 grants SELECT on `app.schema_migrations` (0001 is checksummed and cannot be edited). The pool `configure` hook verifies `current_user`/`session_user`/attributes/membership/ownership on every new connection and discards wrong-identity connections. `/api/ready` re-checks on the borrowed connection and reports `db_role`. The worker exits 3 on mismatch. Prod defaults to `app_runtime`; `postgres`/`app_backend` etc. are rejected as `DB_RUNTIME_ROLE`. 18 new integration tests run ingest/review/webhook/worker as a throwaway login.
- **Remaining:** Supabase owner steps (docs/SUPABASE_RUNTIME_ROLE.md) are not executed or verified.
