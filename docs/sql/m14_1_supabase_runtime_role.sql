-- M14.1 — restricted runtime login for the API and worker (OWNER-OPERATED, REVIEW BEFORE RUNNING).
-- Grounded in backend/migrations/0001_init.sql (NOLOGIN group app_backend + its grants/RLS
-- policies) and 0002_runtime_readiness_grant.sql. Run as the schema owner (`postgres`) only
-- AFTER migration 0002 is applied. Contains NO password: set it afterwards with psql
-- `\password app_runtime` (client-side SCRAM hashing; plaintext is never sent or logged).
-- Not executed by Claude; Supabase was not contacted.

BEGIN;

-- Preconditions: fail loudly instead of half-applying.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_backend') THEN
    RAISE EXCEPTION 'app_backend missing: apply migration 0001 first';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM app.schema_migrations WHERE version = '0002') THEN
    RAISE EXCEPTION 'migration 0002 not applied: run python -m app.persistence.migrate as owner first';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
    RAISE EXCEPTION 'app_runtime already exists: inspect it (verification queries) instead of re-running';
  END IF;
END
$$;

-- Login role with no password yet (cannot authenticate until \password is set).
CREATE ROLE app_runtime
  LOGIN INHERIT
  NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION
  CONNECTION LIMIT 20;

-- The only privilege source: membership in the migration-defined group. INHERIT makes the
-- grants and the `backend_all` RLS policies apply without SET ROLE.
GRANT app_backend TO app_runtime;

COMMIT;

-- ---------------------------------------------------------------- verification (read-only)
-- Expect: f f f f t t f
SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolcanlogin, rolinherit, rolreplication
  FROM pg_roles WHERE rolname = 'app_runtime';
-- Expect exactly one row: app_backend
SELECT g.rolname FROM pg_auth_members m
  JOIN pg_roles g ON g.oid = m.roleid JOIN pg_roles u ON u.oid = m.member
 WHERE u.rolname = 'app_runtime';
-- Expect 0 (owns nothing)
SELECT count(*) FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner
 WHERE r.rolname IN ('app_runtime', 'app_backend');

-- ---------------------------------------------------------------- rollback (only after the
-- API and worker secrets point back elsewhere; see docs/SUPABASE_RUNTIME_ROLE.md)
-- REVOKE app_backend FROM app_runtime;
-- DROP ROLE app_runtime;
