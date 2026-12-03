# Supabase runtime role setup (M14.1, owner-operated)

**Status:** prepared locally, **not executed**. Supabase was not contacted while this was prepared.
Every step below changes the production database or deployed secrets, so the owner must
review and authorise it explicitly.

## Why

Before M14.1 the API and worker connected as `postgres`, the owner of every `app.*` table.
An owner bypasses table grants. On Supabase, `postgres` also has BYPASSRLS. That bypass
silently disables the append-only guarantees from migration 0001: no UPDATE or DELETE on
`submissions`, `extraction_results`, `enrichment_results`, `llm_call_logs`,
`review_versions`, `webhook_attempts`, `audit_events` and `batch_events`.

## Role design (from the migrations)

| Role | Created by | Attributes | Privileges |
|---|---|---|---|
| `app_backend` | migration 0001 | NOLOGIN, no superuser/bypassrls/createdb/createrole | USAGE on schema `app`; SELECT/INSERT/UPDATE on 10 mutable tables; SELECT/INSERT on the 8 append-only tables; USAGE on `audit_events_id_seq`; EXECUTE on `app.append_batch_event`; `backend_all` RLS policy on all 18 tables; **SELECT on `app.schema_migrations` (migration 0002)** |
| `app_runtime` | owner, out-of-band (this guide) | LOGIN, INHERIT, NOSUPERUSER, NOBYPASSRLS, NOCREATEDB, NOCREATEROLE, NOREPLICATION | member of `app_backend` only, owns nothing |
| `postgres` | Supabase | owner | used **only** to run migrations and this setup |

`app_backend` stays a NOLOGIN group, which the migration's comment and the M14 test require.
The application never uses `SET ROLE`. It logs in as `app_runtime` and inherits the group's
privileges.

The application enforces this design. In `APP_ENV=prod` the expected role defaults to
`app_runtime`, or the value of `DB_RUNTIME_ROLE`. Every new pool connection is checked before
the application uses it. The pool discards the connection if any of these is true:

- `current_user` is not the expected role;
- `session_user` differs from `current_user`;
- the role is SUPERUSER, BYPASSRLS, CREATEROLE or CREATEDB;
- the role does not inherit `app_backend`;
- the role owns the schema or any `app` table.

When a connection is rejected:

- `/api/ready` returns 503 with `db_role: {expected, actual, status, problems}`.
- Ingest returns 503 and stores nothing.
- The worker exits with code 3 before it claims any job.
- `DB_RUNTIME_ROLE` cannot be set to `postgres`, `supabase_admin`, `service_role` or `app_backend`.

## Order of operations

Follow this order. Deploying the new code while `DATABASE_URL` is still `postgres` makes the
API not-ready by design. The *current* code already works when it connects as `app_runtime`.

### 0. Prerequisites

- `psql` installed locally.
- The owner (`postgres`) session-pooler connection string from Supabase → Connect →
  **Session pooler** (`postgres.<project-ref>@aws-0-<region>.pooler.supabase.com:5432`).
- Keep every password out of shell history, files, Git and chat. Enter passwords at hidden
  prompts. Do not paste them into commands.

### 1. Apply migration 0002 as owner

Migration 0002 is a single statement: `GRANT SELECT ON app.schema_migrations TO app_backend`.
Without it a non-owner runtime role can never pass `/api/ready`.

```bash
cd backend
read -rs OWNER_DATABASE_URL   # paste the owner session-pooler URL; nothing is echoed
export OWNER_DATABASE_URL
APP_ENV=prod python -m app.persistence.migrate --database-url "$OWNER_DATABASE_URL"
# expected output lists 0002 as applied (0001 is already recorded)
```

The migration runner is advisory-locked and idempotent. It refuses to run if the checksum of
an already-applied file has changed.

### 2. Create the role

Review [`docs/sql/m14_1_supabase_runtime_role.sql`](sql/m14_1_supabase_runtime_role.sql),
then run it as owner:

```bash
psql "$OWNER_DATABASE_URL" -v ON_ERROR_STOP=1 -f docs/sql/m14_1_supabase_runtime_role.sql
```

The script checks its preconditions (0001 and 0002 applied, `app_runtime` not yet present),
creates the role without a password, grants membership, and prints the three verification
queries. Expected results: `f f f f t t f`, then `app_backend` as the only membership, then
`0` owned relations.

Run it with psql, not the Supabase SQL editor. The editor keeps query history, and step 3
needs psql anyway.

### 3. Set the password securely

```bash
psql "$OWNER_DATABASE_URL"
postgres=> \password app_runtime
```

psql asks for the password twice, hashes it client-side (SCRAM-SHA-256) and sends only
the hash. The plaintext never reaches server logs or `pg_stat_statements`. Generate it
locally, for example `python -c "import secrets; print(secrets.token_urlsafe(32))"`, and
store it in a password manager. `token_urlsafe` output needs no URL-encoding.

### 4. Build the runtime connection string

Use the same session-pooler host and port as the owner URL. Change only the user and password:

```
postgresql://app_runtime.<project-ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres
```

- The username **must** carry the project suffix (`app_runtime.<project-ref>`). Supavisor
  routes on it, and the server-side role is `app_runtime`.
- Use port 5432 (session mode). The app rejects 6543 and the IPv6-only direct host in prod.
- `sslmode=require` is added automatically for `*.supabase.com` hosts.

Check it before touching deployed secrets. The query returns only role names:

```bash
read -rs RUNTIME_DATABASE_URL; export RUNTIME_DATABASE_URL
psql "$RUNTIME_DATABASE_URL" -Atc "select current_user, session_user"
# expected: app_runtime|app_runtime
psql "$RUNTIME_DATABASE_URL" -Atc "update app.audit_events set outcome = outcome where false"
# expected: ERROR: permission denied for table audit_events
```

### 5. Update deployed secrets

- **Render (API):** set `DATABASE_URL` to the runtime URL and `DB_RUNTIME_ROLE=app_runtime`.
  Keep `RUN_MIGRATIONS_ON_START=false` or leave it unset. The runtime role cannot run DDL,
  so migrations always run as owner (step 1), never from the container.
- **GitHub Actions (worker):** set the repo secret. `gh` reads the value from stdin, so it
  never enters shell history:
  ```bash
  printf '%s' "$RUNTIME_DATABASE_URL" | gh secret set DATABASE_URL
  ```
  `.github/workflows/queue-worker.yml` already sets `DB_RUNTIME_ROLE: app_runtime`.
- Afterwards: `unset OWNER_DATABASE_URL RUNTIME_DATABASE_URL`.

### 6. Deploy the M14.1 code, then verify

1. `GET https://<api>/api/ready` must return 200 with
   `"db_role": {"expected": "app_runtime", "actual": "app_runtime", "status": "ok"}`.
2. Trigger the worker workflow manually. Its log must contain `worker database identity`
   with `actual: app_runtime, status: ok`, and the run must not exit with code 3.
3. As owner, run this read-only query. Every row must show `app_runtime`:
   ```sql
   select application_name, usename, count(*) from pg_stat_activity
    where application_name like 'lead-triage-%' group by 1, 2;
   ```
4. Submit a smoke lead and confirm it is stored. Update the deployment log.

## Rollback

- **Bad password or URL:** `/api/ready` reports `db: unreachable` and the worker exits 1.
  Repeat steps 3–5. No data is at risk.
- **The role must go:** first point both secrets at a working identity, then run as owner:
  `REVOKE app_backend FROM app_runtime; DROP ROLE app_runtime;`
- **Return to `postgres` (not recommended):** this requires redeploying the pre-M14.1
  commit, because M14.1 code deliberately refuses `postgres` in prod. Doing so reopens the
  security blocker.
- **Migration 0002** grants read-only access to the migration ledger and is safe to keep.
  Do not delete its `schema_migrations` row. A later migration can revoke the grant if needed.

## What is verified vs not

- **Verified locally** (`lead_triage_dev` / `lead_triage_test`): the full role design,
  fail-closed behaviour, the application flows, the worker, and append-only denials.
  See `docs/DEPLOYMENT_LOG.md` (M14.1).
- **Not verified on Supabase:** Supavisor authentication of a custom role
  (`app_runtime.<ref>`), Supabase's own role attributes, and the steps above.
  Confirm them during steps 4 and 6.
