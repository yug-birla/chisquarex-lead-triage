# M15 — Multi-tenant authentication and isolation (review before production)

**Status (2026-12-03):** implemented and verified **locally only**. Migration 0003 has **not**
been applied to Supabase. Nothing has been pushed or deployed. This document is the
reviewable report required before those steps.

## 1. Authentication

- **Provider:** Supabase Auth, on the existing project `neqtxoeigylzluzghqci`. The project
  signs access tokens with **ES256**; its JWKS is public at
  `https://<ref>.supabase.co/auth/v1/.well-known/jwks.json` (checked read-only).
- **Backend** (`app/security/auth.py`):
  - verifies the signature against the JWKS;
  - requires `iss` = `<SUPABASE_URL>/auth/v1`, `aud` = `authenticated`, and `exp`, `iat`, `sub`;
  - allows a 30 s clock leeway;
  - accepts only ES256/RS256 (HS*, `none` and the anon role are rejected);
  - caches the JWKS (600 s) and refreshes it on an unknown `kid` (key rotation).
- **Trusted identity:** only the verified `sub`. No user or workspace id from a request body,
  query, URL or browser state is trusted on its own.
- **Frontend:**
  - `@supabase/supabase-js` 2.119.1 with the **publishable** key only (PKCE flow);
  - screens for sign-up, sign-in, sign-out, forgot password and reset password;
  - the session survives a refresh and tokens refresh automatically;
  - a rejected token is refreshed once, then the user is signed out;
  - the post-login redirect accepts only same-origin app paths.
- **Kept out of the browser:** no database URL, service-role key or LLM key is in the bundle
  (checked). supabase-js stores only the user's own session in `localStorage`.

## 2. Workspace model (migration 0003)

| Table | Purpose |
|---|---|
| `workspaces` (uuid PK) | Tenant |
| `workspace_members` (PK `workspace_id, user_id`, `role` owner/member) | Membership; index on `(user_id, created_at)` |
| `workspace_invites` | Single-use, 7-day invite codes (SHA-256 hash only) |
| `ingest_keys` | Website ingestion credentials (SHA-256 hash + display prefix) |

- On first sign-in, `GET /api/me` creates a personal workspace with the user as owner. The
  same account sees that workspace from every device or browser.
- An owner creates an invite code. Another user redeems it at `POST /api/workspaces/join`
  and becomes a member.
- `X-Workspace-Id` chooses between a user's workspaces, and is honoured **only** if the
  verified user is a member. Otherwise the request gets 403 `WORKSPACE_FORBIDDEN`.

## 3. Tenant ownership of every entity

The column `workspace_id uuid NOT NULL` was added to:

- `leads`, `batches`, `batch_rows`, `submissions`, `pipeline_runs`
- `extraction_results`, `enrichment_results`, `llm_call_logs`
- `review_versions`, `webhook_deliveries`, `webhook_attempts`
- `job_queue`, `audit_events`, `batch_events`

`webhook_configs` is now one row per workspace (PK `workspace_id`).

Additional integrity rules:

- **Same-workspace references:** 26 composite foreign keys of the form
  `(workspace_id, parent_id) → parent(workspace_id, id)`. A child row can never reference
  another workspace's record, even when written by the owner.
- **Uniqueness per workspace:** lead fingerprint, webhook delivery idempotency key, and
  active job idempotency key.
- **Global tables (no customer data):** `llm_provider_state`, `worker_runs`,
  `worker_signals`, `schema_migrations`.
- **Existing rows:** if any exist, they move to one member-less `Legacy (pre-tenancy data)`
  workspace that no customer can see. Supabase has no tenant rows, so it gets **no** legacy
  workspace.
- **Removed:** the seeded global webhook row with `url IS NULL`. It held no customer data.

## 4. RLS design

- **Tenant context:** carried in the session settings `app.workspace_id`, `app.user_id` and
  `app.scope`.
  - Set on **every pooled checkout** from a `ContextVar` (`app/persistence/tenant.py`).
  - Cleared by the pool `reset` callback when a connection is returned.
  - No context means no rows are visible and inserts fail.
- **Tenant tables:** policy `tenant_isolation`:
  `USING / WITH CHECK (workspace_id = app.current_workspace_id())`. This applies to
  `app_backend`, so it also applies to `app_runtime`.
- **Job queue:** `job_queue` is additionally visible in `system` scope (worker scheduling
  only). Its rows hold ids and scheduling state, no lead content.
- **Membership tables:** `workspaces` and `workspace_members` can only be read by their
  members.
- **Trusted helpers:** three `SECURITY DEFINER` functions run before a workspace context
  exists: `ensure_user_workspace`, `redeem_workspace_invite`, `resolve_ingest_key`. Each has
  a pinned `search_path` and EXECUTE only for `app_backend`.
- **Unchanged:** `app_runtime` still has no BYPASSRLS and owns nothing. All 8 append-only
  tables still refuse UPDATE and DELETE.

## 5. API and worker

- **Deny-by-default middleware** (`app/api/auth_middleware.py`):
  - every `/api` route needs a verified member, except `/api/health`, `/api/ready` and the docs;
  - unknown `/api` routes return 401 before routing;
  - this covers overview, leads, detail, trace, review, review history, batches, export,
    webhook settings and history, and retry.
- **SSE:** `POST /api/batches/{id}/stream-ticket` returns a 120 s HMAC ticket bound to
  (batch, workspace, user). `EventSource` cannot send an Authorization header, so it passes
  the ticket in the query string.
- **CSV export:** downloaded with an authenticated fetch.
- **Webhook settings:** per workspace and **owner only**. `OPERATOR_SECRET` no longer grants
  any customer access; it is reserved for platform administration.
- **Ingest keys** (`X-Ingest-Key`):
  - create-only and bound to one workspace;
  - the response is `{accepted, submission_id, request_id}` only, so a duplicate can't reveal
    an existing lead;
  - cannot read, review or export;
  - revocable.
- **Worker:** claims, sweeps and due-checks run in `system` scope (job queue only). Each
  claimed job then runs in its own `workspace_id` scope. The sweep switches workspace per job,
  locally to its transaction.

## 6. Verification (local: `lead_triage_test` and a dedicated `lead_triage_tenancy` database)

`tests/integration/test_tenancy.py` has 22 tests. The app runs as a restricted LOGIN role
that inherits `app_backend`, so RLS is really enforced. They cover:

1. User A creates and reads Workspace A leads.
2. User B creates and reads Workspace B leads.
3. User A cannot list, read, see the trace of, see review history of, see webhook attempts
   of, approve, reject, retry or export B's leads, and B's overview doesn't count them.
4. The same holds from B towards A.
5. A foreign id returns 404 with no data in the body.
6. Cross-tenant batch detail, list, stream ticket and CSV are denied. A ticket replayed for
   another batch, a forged ticket, or no ticket returns 401.
7. Review history, webhook attempts and webhook settings are isolated per workspace.
8. A forged `X-Workspace-Id` returns 403. A `workspace_id` in the query or body is ignored.
9. Logged out returns 401 on 8 endpoints. Expired, wrong-issuer, wrong-audience,
   foreign-key, unknown-kid, HS256, malformed and anon-role tokens all return 401.
10. Two independent app instances with separately issued tokens for one account return the
    same workspace, leads and review history.
11. An invited member sees A's data but has no owner powers. An invite works only once.
12. The worker processes a crashed job from each workspace in that job's own workspace. A
    composite FK stops a cross-workspace child row even for the owner.
13. Directly as the runtime role:
    - no context: 0 rows and inserts fail;
    - in A: only A's rows; an UPDATE of B's row affects 0 rows; inserting or moving a row
      into B raises an RLS violation;
    - append-only UPDATE and DELETE are still denied;
    - `system` scope sees no leads or submissions.

Plus: an ingest key is create-only, bound to its workspace, and revocable, and first sign-in
creates exactly one workspace.

**Regression:**

- Backend: **720 passed** (17 live-marker tests deselected). Ruff and format are clean.
- Frontend: **104 passed**. ESLint and the Vite build are clean.
- `npm audit --omit=dev`: one remaining React Router v6 open-redirect advisory, fixed only in
  v7 (a major upgrade). It is mitigated in our only redirect flow by `safeRedirect`, which
  has a test.

## 7. Migration 0003

- File `backend/migrations/0003_workspace_tenancy.sql`
- SHA-256 checksum `8370fb1a862897c86b766baae6b2d972567bc1a80d42f774e1d51608bc91a1d7`
- Forward-only. Migrations 0001 and 0002 are unchanged (checksums `b3df9233…`, `98fc57f1…`).
- Tested on both a fresh database and an upgrade with legacy rows.

## 8. Remaining production steps (in order; not yet performed)

1. **Supabase migration:** as owner, using the repo runner, apply 0003. Then verify the
   ledger checksum, that no legacy workspace was created, and the policies, and re-run the
   `app_runtime` permission checks under tenant context.
2. **Supabase Auth configuration:**
   - Site URL = the Pages origin.
   - Redirect URLs = `<origin>/overview` and `<origin>/reset-password`.
   - Keep email confirmation on.
   - Optional: set SMTP. The default sender is heavily rate-limited.
3. **Render (API):**
   - Set `SUPABASE_URL=https://neqtxoeigylzluzghqci.supabase.co`.
   - Set `DATABASE_URL` (app_runtime pooler URL) and `DB_RUNTIME_ROLE=app_runtime`.
   - Set `FRONTEND_ORIGIN=<https Pages origin>`, `OPERATOR_SECRET`, `GEMINI_API_KEY_1` and
     `GROQ_API_KEY`.
   - Keep `RUN_MIGRATIONS_ON_START=false`.
4. **Cloudflare Pages:** set `VITE_API_BASE_URL`, `VITE_SUPABASE_URL` and
   `VITE_SUPABASE_PUBLISHABLE_KEY` (publishable key only).
5. **GitHub Actions worker:** no new variables are needed (the worker does not verify user
   tokens). `DATABASE_URL` must hold the app_runtime URL.
6. **Push** the local commits to GitHub.
7. **Deploy and verify:**
   - `/api/ready` shows `app_runtime` and `llm_configured`.
   - Sign up two real accounts.
   - Repeat the cross-tenant checks against production with synthetic leads only.
   - Run the worker once.
