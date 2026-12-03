-- 0003: multi-tenant workspaces, membership, tenant-bound ingest keys and RLS isolation.
--
-- Tenant context is carried in session settings that the API/worker set on every pooled
-- connection checkout (backend/app/persistence/db.py) from *verified* identity only:
--   app.workspace_id  the workspace whose rows are visible/writable
--   app.user_id       the verified Supabase Auth user (membership lookups only)
--   app.scope         'system' for the worker's cross-workspace job claiming (job_queue only)
-- With no context nothing tenant-owned is visible, and inserts fail (workspace_id NOT NULL).
-- RLS policies apply to app_backend and therefore to its LOGIN member app_runtime; the schema
-- owner (migrations, SECURITY DEFINER helpers) is unaffected. No role gains BYPASSRLS.

-- ---------------------------------------------------------------- context helpers
CREATE FUNCTION app.current_workspace_id() RETURNS uuid
LANGUAGE sql STABLE AS $$ SELECT nullif(current_setting('app.workspace_id', true), '')::uuid $$;

CREATE FUNCTION app.current_user_id() RETURNS uuid
LANGUAGE sql STABLE AS $$ SELECT nullif(current_setting('app.user_id', true), '')::uuid $$;

CREATE FUNCTION app.current_scope() RETURNS text
LANGUAGE sql STABLE AS $$ SELECT coalesce(current_setting('app.scope', true), '') $$;

-- ---------------------------------------------------------------- tenancy model
CREATE TABLE app.workspaces (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name        text NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- user_id is the Supabase Auth subject (auth.users.id). No FK: the auth schema is managed by
-- Supabase and absent from local databases; the API only ever writes verified subjects.
CREATE TABLE app.workspace_members (
  workspace_id  uuid NOT NULL REFERENCES app.workspaces (id) ON DELETE CASCADE,
  user_id       uuid NOT NULL,
  role          text NOT NULL CHECK (role IN ('owner', 'member')),
  email         text,
  created_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (workspace_id, user_id)
);
CREATE INDEX workspace_members_user_idx ON app.workspace_members (user_id, created_at);

-- Single-use invite codes; only the SHA-256 hash is stored.
CREATE TABLE app.workspace_invites (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id  uuid NOT NULL DEFAULT app.current_workspace_id() REFERENCES app.workspaces (id) ON DELETE CASCADE,
  code_hash     char(64) NOT NULL UNIQUE,
  role          text NOT NULL DEFAULT 'member' CHECK (role IN ('member')),
  created_by    uuid NOT NULL,
  expires_at    timestamptz NOT NULL,
  redeemed_by   uuid,
  redeemed_at   timestamptz,
  revoked_at    timestamptz,
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX workspace_invites_ws_idx ON app.workspace_invites (workspace_id, created_at DESC);

-- Tenant-bound ingestion credentials for customer websites: they can only CREATE leads in
-- their workspace. Only the SHA-256 hash and a display prefix are stored.
CREATE TABLE app.ingest_keys (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id  uuid NOT NULL DEFAULT app.current_workspace_id() REFERENCES app.workspaces (id) ON DELETE CASCADE,
  label         text NOT NULL CHECK (length(label) BETWEEN 1 AND 80),
  key_prefix    text NOT NULL,
  key_hash      char(64) NOT NULL UNIQUE,
  created_by    uuid NOT NULL,
  created_at    timestamptz NOT NULL DEFAULT now(),
  last_used_at  timestamptz,
  revoked_at    timestamptz
);
CREATE INDEX ingest_keys_ws_idx ON app.ingest_keys (workspace_id, created_at DESC);

-- ---------------------------------------------------------------- legacy rows
-- Rows created before tenancy (local development data) move to one member-less "Legacy"
-- workspace that no customer can see. A fresh database (e.g. a newly provisioned Supabase
-- project) has no such rows and gets no legacy workspace. The seeded, never-configured
-- global webhook row (url IS NULL) holds no customer data and is removed below.
DO $$
DECLARE
  legacy uuid;
BEGIN
  IF EXISTS (SELECT 1 FROM app.leads) OR EXISTS (SELECT 1 FROM app.batches)
     OR EXISTS (SELECT 1 FROM app.job_queue) OR EXISTS (SELECT 1 FROM app.audit_events)
     OR EXISTS (SELECT 1 FROM app.webhook_configs WHERE url IS NOT NULL) THEN
    INSERT INTO app.workspaces (name) VALUES ('Legacy (pre-tenancy data)') RETURNING id INTO legacy;
    PERFORM set_config('app.workspace_id', legacy::text, true);  -- local to this migration
  END IF;
END
$$;

-- ---------------------------------------------------------------- workspace_id everywhere
-- ADD COLUMN evaluates the default per existing row, so legacy rows receive the legacy id.
DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'leads', 'batches', 'batch_rows', 'submissions', 'pipeline_runs', 'extraction_results',
    'enrichment_results', 'llm_call_logs', 'review_versions', 'webhook_deliveries',
    'webhook_attempts', 'job_queue', 'audit_events', 'batch_events'
  ] LOOP
    EXECUTE format('ALTER TABLE app.%I ADD COLUMN workspace_id uuid DEFAULT app.current_workspace_id()', t);
    EXECUTE format('ALTER TABLE app.%I ALTER COLUMN workspace_id SET NOT NULL', t);
    EXECUTE format('ALTER TABLE app.%I ADD CONSTRAINT %I FOREIGN KEY (workspace_id) REFERENCES app.workspaces (id)', t, t || '_workspace_fk');
    EXECUTE format('ALTER TABLE app.%I ADD CONSTRAINT %I UNIQUE (workspace_id, %s)', t, t || '_ws_pk_key',
                   CASE t WHEN 'batch_events' THEN 'batch_id, seq' ELSE 'id' END);
  END LOOP;
END
$$;

-- Same-workspace referential integrity: every single-column FK between tenant tables gets a
-- composite twin (workspace_id, col) -> parent (workspace_id, id), so a row can never point at
-- another workspace's record even if application code passed a foreign id.
DO $$
DECLARE
  r record;
  tenant text[] := ARRAY['leads', 'batches', 'batch_rows', 'submissions', 'pipeline_runs',
    'extraction_results', 'enrichment_results', 'llm_call_logs', 'review_versions',
    'webhook_deliveries', 'webhook_attempts', 'job_queue', 'audit_events', 'batch_events'];
BEGIN
  FOR r IN
    SELECT c.conname, child.relname AS child, a.attname AS col, parent.relname AS parent
      FROM pg_constraint c
      JOIN pg_class child ON child.oid = c.conrelid
      JOIN pg_class parent ON parent.oid = c.confrelid
      JOIN pg_namespace n ON n.oid = child.relnamespace
      JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
     WHERE c.contype = 'f' AND n.nspname = 'app' AND array_length(c.conkey, 1) = 1
       AND child.relname = ANY(tenant) AND parent.relname = ANY(tenant)
     ORDER BY 1
  LOOP
    EXECUTE format(
      'ALTER TABLE app.%I ADD CONSTRAINT %I FOREIGN KEY (workspace_id, %I) REFERENCES app.%I (workspace_id, id)',
      r.child, left(r.conname, 50) || '_ws', r.col, r.parent);
  END LOOP;
END
$$;

-- Uniqueness becomes per workspace (deduplication must never match another tenant's lead).
ALTER TABLE app.leads DROP CONSTRAINT leads_fingerprint_key;
ALTER TABLE app.leads ADD CONSTRAINT leads_workspace_fingerprint_key UNIQUE (workspace_id, fingerprint);
ALTER TABLE app.webhook_deliveries DROP CONSTRAINT webhook_deliveries_idempotency_key_key;
ALTER TABLE app.webhook_deliveries
  ADD CONSTRAINT webhook_deliveries_workspace_idempotency_key UNIQUE (workspace_id, idempotency_key);
DROP INDEX app.job_queue_active_idempotency;
CREATE UNIQUE INDEX job_queue_active_idempotency
  ON app.job_queue (workspace_id, idempotency_key) WHERE status IN ('QUEUED', 'RUNNING');

CREATE INDEX leads_ws_created_idx ON app.leads (workspace_id, created_at DESC);
CREATE INDEX batches_ws_created_idx ON app.batches (workspace_id, created_at DESC);
CREATE INDEX audit_events_ws_time_idx ON app.audit_events (workspace_id, occurred_at DESC);

-- ---------------------------------------------------------------- per-workspace webhooks
DELETE FROM app.webhook_configs WHERE url IS NULL;  -- seeded global default, no customer data
ALTER TABLE app.webhook_configs ADD COLUMN workspace_id uuid DEFAULT app.current_workspace_id();
ALTER TABLE app.webhook_configs DROP CONSTRAINT webhook_configs_pkey;
ALTER TABLE app.webhook_configs DROP COLUMN id;
ALTER TABLE app.webhook_configs ALTER COLUMN workspace_id SET NOT NULL;
ALTER TABLE app.webhook_configs ADD PRIMARY KEY (workspace_id);
ALTER TABLE app.webhook_configs
  ADD CONSTRAINT webhook_configs_workspace_fk FOREIGN KEY (workspace_id) REFERENCES app.workspaces (id) ON DELETE CASCADE;

-- ---------------------------------------------------------------- RLS
ALTER TABLE app.workspaces ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.workspace_members ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.workspace_invites ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.ingest_keys ENABLE ROW LEVEL SECURITY;

DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'leads', 'batches', 'batch_rows', 'submissions', 'pipeline_runs', 'extraction_results',
    'enrichment_results', 'llm_call_logs', 'review_versions', 'webhook_configs',
    'webhook_deliveries', 'webhook_attempts', 'audit_events', 'batch_events',
    'workspace_invites', 'ingest_keys'
  ] LOOP
    EXECUTE format('DROP POLICY IF EXISTS backend_all ON app.%I', t);
    EXECUTE format(
      'CREATE POLICY tenant_isolation ON app.%I FOR ALL TO app_backend'
      ' USING (workspace_id = app.current_workspace_id())'
      ' WITH CHECK (workspace_id = app.current_workspace_id())', t);
  END LOOP;
END
$$;

-- The worker claims due jobs across workspaces in 'system' scope. job_queue rows hold only ids
-- and scheduling state (no lead content); every other tenant table stays invisible in that
-- scope, and each claimed job is then processed in its own workspace context.
DROP POLICY backend_all ON app.job_queue;
CREATE POLICY tenant_or_scheduler ON app.job_queue FOR ALL TO app_backend
  USING (workspace_id = app.current_workspace_id() OR app.current_scope() = 'system')
  WITH CHECK (workspace_id = app.current_workspace_id() OR app.current_scope() = 'system');

CREATE POLICY member_read ON app.workspaces FOR SELECT TO app_backend
  USING (id = app.current_workspace_id()
         OR id IN (SELECT m.workspace_id FROM app.workspace_members m
                    WHERE m.user_id = app.current_user_id()));
CREATE POLICY member_read ON app.workspace_members FOR SELECT TO app_backend
  USING (user_id = app.current_user_id() OR workspace_id = app.current_workspace_id());

-- Global, non-customer tables keep backend_all from 0001: llm_provider_state, worker_runs,
-- worker_signals (and app.schema_migrations, read-only since 0002).

-- ---------------------------------------------------------------- grants
GRANT SELECT ON app.workspaces, app.workspace_members TO app_backend;
GRANT SELECT, INSERT, UPDATE ON app.workspace_invites, app.ingest_keys TO app_backend;
GRANT SELECT, INSERT, UPDATE ON app.webhook_configs TO app_backend;  -- unchanged privileges

-- ---------------------------------------------------------------- trusted helpers
-- SECURITY DEFINER (owner) functions for the three operations that must happen before a
-- workspace context exists. The API passes only the *verified* token subject / key hash.
CREATE FUNCTION app.ensure_user_workspace(p_user uuid, p_email text)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, app AS $$
DECLARE
  ws uuid;
BEGIN
  IF p_user IS NULL THEN
    RAISE EXCEPTION 'user required' USING ERRCODE = 'invalid_parameter_value';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('ensure_user_workspace'), hashtext(p_user::text));
  SELECT workspace_id INTO ws FROM app.workspace_members
   WHERE user_id = p_user ORDER BY created_at, workspace_id LIMIT 1;
  IF ws IS NULL THEN
    INSERT INTO app.workspaces (name)
      VALUES (left(coalesce(nullif(split_part(p_email, '@', 1), ''), 'My') || '''s workspace', 120))
      RETURNING id INTO ws;
    INSERT INTO app.workspace_members (workspace_id, user_id, role, email) VALUES (ws, p_user, 'owner', p_email);
    INSERT INTO app.webhook_configs (workspace_id, url, enabled) VALUES (ws, NULL, true);
  END IF;
  RETURN ws;
END
$$;

CREATE FUNCTION app.redeem_workspace_invite(p_user uuid, p_email text, p_code_hash text)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, app AS $$
DECLARE
  inv app.workspace_invites%ROWTYPE;
BEGIN
  SELECT * INTO inv FROM app.workspace_invites WHERE code_hash = p_code_hash FOR UPDATE;
  IF NOT FOUND OR inv.revoked_at IS NOT NULL OR inv.redeemed_at IS NOT NULL OR inv.expires_at <= now() THEN
    RETURN NULL;
  END IF;
  INSERT INTO app.workspace_members (workspace_id, user_id, role, email)
    VALUES (inv.workspace_id, p_user, inv.role, p_email) ON CONFLICT DO NOTHING;
  UPDATE app.workspace_invites SET redeemed_by = p_user, redeemed_at = now() WHERE id = inv.id;
  RETURN inv.workspace_id;
END
$$;

CREATE FUNCTION app.resolve_ingest_key(p_key_hash text)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, app AS $$
DECLARE
  ws uuid;
BEGIN
  UPDATE app.ingest_keys SET last_used_at = now()
   WHERE key_hash = p_key_hash AND revoked_at IS NULL
   RETURNING workspace_id INTO ws;
  RETURN ws;
END
$$;

REVOKE ALL ON FUNCTION app.ensure_user_workspace(uuid, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION app.redeem_workspace_invite(uuid, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION app.resolve_ingest_key(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.ensure_user_workspace(uuid, text) TO app_backend;
GRANT EXECUTE ON FUNCTION app.redeem_workspace_invite(uuid, text, text) TO app_backend;
GRANT EXECUTE ON FUNCTION app.resolve_ingest_key(text) TO app_backend;
GRANT EXECUTE ON FUNCTION app.current_workspace_id(), app.current_user_id(), app.current_scope() TO app_backend;
