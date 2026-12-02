-- 0001_init: core schema for the Lead Intake & Triage Pipeline (IMPLEMENTATION_PLAN.md §6).
-- All objects live in schema "app", which is NOT exposed through the Supabase Data API (C-12).
-- Enum-like columns are text + CHECK constraints for simpler migrations.

CREATE SCHEMA IF NOT EXISTS app;

-- Least-privilege backend role (§6.3). NOLOGIN: a login role/password is granted to it
-- out-of-band by the operator, so no credential ever appears in a migration.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_backend') THEN
    CREATE ROLE app_backend NOLOGIN;
  END IF;
END
$$;

CREATE OR REPLACE FUNCTION app.touch_updated_at() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  NEW.updated_at := now();
  RETURN NEW;
END
$$;

-- ---------------------------------------------------------------- leads
CREATE TABLE app.leads (
  id                         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  fingerprint                char(64) NOT NULL UNIQUE,
  source                     text NOT NULL CHECK (source IN ('email', 'form', 'dm', 'transcript')),
  external_id                text,
  lead_status                text CHECK (lead_status IN ('AUTO_QUALIFIED', 'NEEDS_REVIEW', 'REJECTED', 'APPROVED')),
  processing_status          text NOT NULL DEFAULT 'PENDING'
                               CHECK (processing_status IN ('PENDING', 'PROCESSING', 'COMPLETED', 'FAILED')),
  webhook_status             text NOT NULL DEFAULT 'NOT_REQUIRED'
                               CHECK (webhook_status IN ('NOT_REQUIRED', 'PENDING', 'DELIVERED', 'FAILED')),
  current_pipeline_run_id    uuid,
  current_extraction_id      uuid,
  current_review_version_id  uuid,
  routing_reason             text,
  routing_rules              jsonb,
  -- Denormalized final fields (reviewed values when reviewed) for filtering and export.
  contact_name               text,
  email                      text,
  company_name               text,
  company_domain             text,
  intent                     text CHECK (intent IN ('SALES', 'PARTNERSHIP', 'SUPPORT', 'SPAM', 'UNKNOWN')),
  urgency                    text CHECK (urgency IN ('HIGH', 'MEDIUM', 'LOW')),
  budget                     text,
  summary                    text,
  confidence_score           numeric(4, 3) CHECK (confidence_score >= 0 AND confidence_score <= 1),
  domain_valid               boolean,
  is_free_email              boolean,
  website_live               boolean,
  website_status_code        integer,
  website_title              text,
  duplicate_count            integer NOT NULL DEFAULT 0 CHECK (duplicate_count >= 0),
  created_at                 timestamptz NOT NULL DEFAULT now(),
  updated_at                 timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX leads_status_created_idx ON app.leads (lead_status, created_at DESC);
CREATE INDEX leads_source_created_idx ON app.leads (source, created_at DESC);
CREATE INDEX leads_intent_created_idx ON app.leads (intent, created_at DESC);
CREATE INDEX leads_created_idx ON app.leads (created_at DESC);
CREATE INDEX leads_unfinished_idx ON app.leads (processing_status) WHERE processing_status <> 'COMPLETED';
CREATE TRIGGER leads_touch BEFORE UPDATE ON app.leads
  FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();

-- ---------------------------------------------------------------- batches
CREATE TABLE app.batches (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  filename         text CHECK (char_length(filename) <= 255),
  status           text NOT NULL DEFAULT 'QUEUED'
                     CHECK (status IN ('QUEUED', 'PROCESSING', 'COMPLETED', 'FAILED')),
  total_rows       integer NOT NULL DEFAULT 0,
  valid_rows       integer NOT NULL DEFAULT 0,
  invalid_rows     integer NOT NULL DEFAULT 0,
  queued_rows      integer NOT NULL DEFAULT 0,
  processing_rows  integer NOT NULL DEFAULT 0,
  completed_rows   integer NOT NULL DEFAULT 0,
  failed_rows      integer NOT NULL DEFAULT 0,
  duplicate_rows   integer NOT NULL DEFAULT 0,
  event_seq        bigint NOT NULL DEFAULT 0,
  error_code       text,
  error_message    text,
  created_at       timestamptz NOT NULL DEFAULT now(),
  started_at       timestamptz,
  completed_at     timestamptz,
  updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX batches_created_idx ON app.batches (created_at DESC);
CREATE TRIGGER batches_touch BEFORE UPDATE ON app.batches
  FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();

CREATE TABLE app.batch_rows (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  batch_id       uuid NOT NULL REFERENCES app.batches (id),
  row_number     integer NOT NULL CHECK (row_number >= 1),
  line_number    integer,
  raw_record     jsonb NOT NULL,
  status         text NOT NULL CHECK (status IN ('INVALID', 'QUEUED', 'PROCESSING', 'COMPLETED', 'FAILED')),
  error_code     text,
  error_message  text,
  submission_id  uuid,
  lead_id        uuid REFERENCES app.leads (id),
  is_duplicate   boolean NOT NULL DEFAULT false,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (batch_id, row_number)
);
CREATE INDEX batch_rows_batch_status_idx ON app.batch_rows (batch_id, status);
CREATE TRIGGER batch_rows_touch BEFORE UPDATE ON app.batch_rows
  FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();

-- ---------------------------------------------------------------- submissions (immutable)
CREATE TABLE app.submissions (
  id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  lead_id                 uuid NOT NULL REFERENCES app.leads (id),
  source                  text NOT NULL CHECK (source IN ('email', 'form', 'dm', 'transcript')),
  external_id             text CHECK (char_length(external_id) <= 128),
  raw_text                text NOT NULL,
  fingerprint             char(64) NOT NULL,
  channel                 text NOT NULL CHECK (channel IN ('API', 'FORM', 'CSV')),
  batch_row_id            uuid REFERENCES app.batch_rows (id),
  is_duplicate            boolean NOT NULL DEFAULT false,
  duplicate_match_reason  text CHECK (duplicate_match_reason IN ('EXTERNAL_ID', 'FINGERPRINT')),
  dedupe_conflict         text,
  request_id              text,
  received_at             timestamptz NOT NULL DEFAULT now(),
  CHECK (is_duplicate = (duplicate_match_reason IS NOT NULL))
);
CREATE INDEX submissions_external_idx ON app.submissions (source, external_id) WHERE external_id IS NOT NULL;
CREATE INDEX submissions_lead_idx ON app.submissions (lead_id, received_at);

ALTER TABLE app.batch_rows
  ADD CONSTRAINT batch_rows_submission_fk FOREIGN KEY (submission_id) REFERENCES app.submissions (id);

-- ---------------------------------------------------------------- pipeline runs and results
CREATE TABLE app.pipeline_runs (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  lead_id             uuid NOT NULL REFERENCES app.leads (id),
  submission_id       uuid NOT NULL REFERENCES app.submissions (id),
  trigger             text NOT NULL CHECK (trigger IN ('INGEST', 'RECOVERY', 'REPROCESS')),
  status              text NOT NULL DEFAULT 'PENDING'
                        CHECK (status IN ('PENDING', 'PROCESSING', 'COMPLETED', 'FAILED')),
  current_stage       text NOT NULL DEFAULT 'EXTRACTION'
                        CHECK (current_stage IN ('EXTRACTION', 'ENRICHMENT', 'TRIAGE', 'FINALIZE', 'DONE')),
  extraction_outcome  text CHECK (extraction_outcome IN ('VALID', 'FALLBACK')),
  correlation_id      text NOT NULL,
  error_code          text,
  error_message       text,
  started_at          timestamptz NOT NULL DEFAULT now(),
  finished_at         timestamptz,
  updated_at          timestamptz NOT NULL DEFAULT now()
);
-- At most one active run per lead.
CREATE UNIQUE INDEX pipeline_runs_one_active_per_lead
  ON app.pipeline_runs (lead_id) WHERE status IN ('PENDING', 'PROCESSING');
CREATE INDEX pipeline_runs_lead_idx ON app.pipeline_runs (lead_id, started_at);
CREATE TRIGGER pipeline_runs_touch BEFORE UPDATE ON app.pipeline_runs
  FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();

ALTER TABLE app.leads
  ADD CONSTRAINT leads_current_run_fk FOREIGN KEY (current_pipeline_run_id) REFERENCES app.pipeline_runs (id);

CREATE TABLE app.extraction_results (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  pipeline_run_id     uuid NOT NULL UNIQUE REFERENCES app.pipeline_runs (id),
  provider            text,
  model               text,
  credential_alias    text,
  schema_version      text NOT NULL DEFAULT 'extraction.v1',
  outcome             text NOT NULL CHECK (outcome IN ('VALID', 'FALLBACK')),
  data                jsonb NOT NULL,
  signals             jsonb NOT NULL DEFAULT '{}'::jsonb,
  normalizations      jsonb NOT NULL DEFAULT '[]'::jsonb,
  validation_errors   jsonb NOT NULL DEFAULT '[]'::jsonb,
  raw_output_excerpt  text CHECK (char_length(raw_output_excerpt) <= 4096),
  created_at          timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE app.leads
  ADD CONSTRAINT leads_current_extraction_fk FOREIGN KEY (current_extraction_id) REFERENCES app.extraction_results (id);

CREATE TABLE app.enrichment_results (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  pipeline_run_id      uuid NOT NULL REFERENCES app.pipeline_runs (id),
  check_type           text NOT NULL CHECK (check_type IN ('EMAIL_DOMAIN', 'WEBSITE')),
  status               text NOT NULL CHECK (status IN ('OK', 'NEGATIVE', 'ERROR', 'SKIPPED', 'BLOCKED')),
  target               text,
  domain_valid         boolean,
  is_free_email        boolean,
  mx_hosts             jsonb,
  website_live         boolean,
  website_status_code  integer,
  website_title        text,
  final_url            text,
  errors               jsonb NOT NULL DEFAULT '[]'::jsonb,
  duration_ms          integer,
  created_at           timestamptz NOT NULL DEFAULT now(),
  UNIQUE (pipeline_run_id, check_type)
);

CREATE TABLE app.llm_call_logs (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  pipeline_run_id    uuid REFERENCES app.pipeline_runs (id),
  provider           text NOT NULL,
  model              text,
  credential_alias   text,
  attempt_no         integer NOT NULL,
  outcome            text NOT NULL CHECK (outcome IN (
                       'SUCCESS', 'INVALID_JSON', 'SCHEMA_INVALID', 'TIMEOUT', 'RATE_LIMITED',
                       'QUOTA_EXHAUSTED', 'AUTH_ERROR', 'BAD_REQUEST', 'PROVIDER_ERROR',
                       'NETWORK_ERROR', 'SKIPPED_COOLDOWN')),
  http_status        integer,
  latency_ms         integer,
  prompt_tokens      integer,
  completion_tokens  integer,
  error_message      text,
  created_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX llm_call_logs_run_idx ON app.llm_call_logs (pipeline_run_id, created_at);

CREATE TABLE app.llm_provider_state (
  provider          text NOT NULL,
  credential_alias  text NOT NULL,
  cooldown_until    timestamptz,
  cooldown_reason   text,
  disabled_reason   text,
  updated_at        timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (provider, credential_alias)
);

-- ---------------------------------------------------------------- review
CREATE TABLE app.review_versions (
  id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  lead_id               uuid NOT NULL REFERENCES app.leads (id),
  version               integer NOT NULL CHECK (version >= 1),
  action                text NOT NULL CHECK (action IN ('APPROVE', 'REJECT')),
  reviewer_label        text NOT NULL CHECK (char_length(reviewer_label) BETWEEN 1 AND 80),
  base_extraction_id    uuid REFERENCES app.extraction_results (id),
  final_fields          jsonb NOT NULL,
  changes               jsonb NOT NULL DEFAULT '[]'::jsonb,
  previous_lead_status  text NOT NULL,
  created_at            timestamptz NOT NULL DEFAULT now(),
  UNIQUE (lead_id, version)
);

ALTER TABLE app.leads
  ADD CONSTRAINT leads_current_review_fk FOREIGN KEY (current_review_version_id) REFERENCES app.review_versions (id);

-- ---------------------------------------------------------------- webhooks
CREATE TABLE app.webhook_configs (
  id                smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  url               text,
  enabled           boolean NOT NULL DEFAULT true,
  updated_by_label  text,
  updated_at        timestamptz NOT NULL DEFAULT now()
);
INSERT INTO app.webhook_configs (id, url, enabled) VALUES (1, NULL, true);

CREATE TABLE app.webhook_deliveries (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),  -- also the outbound event_id
  lead_id            uuid NOT NULL REFERENCES app.leads (id),
  event_type         text NOT NULL CHECK (event_type IN ('lead.qualified', 'lead.approved')),
  pipeline_run_id    uuid REFERENCES app.pipeline_runs (id),
  review_version_id  uuid REFERENCES app.review_versions (id),
  payload            jsonb NOT NULL,
  status             text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'DELIVERED', 'FAILED')),
  attempt_count      integer NOT NULL DEFAULT 0,
  next_attempt_at    timestamptz,
  last_status_code   integer,
  last_error_code    text,
  idempotency_key    text NOT NULL UNIQUE,
  created_at         timestamptz NOT NULL DEFAULT now(),
  delivered_at       timestamptz,
  updated_at         timestamptz NOT NULL DEFAULT now(),
  CHECK ((event_type = 'lead.qualified' AND pipeline_run_id IS NOT NULL)
      OR (event_type = 'lead.approved' AND review_version_id IS NOT NULL))
);
CREATE INDEX webhook_deliveries_lead_idx ON app.webhook_deliveries (lead_id, created_at DESC);
CREATE INDEX webhook_deliveries_status_idx ON app.webhook_deliveries (status, created_at DESC);
CREATE TRIGGER webhook_deliveries_touch BEFORE UPDATE ON app.webhook_deliveries
  FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();

CREATE TABLE app.webhook_attempts (
  id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  delivery_id           uuid NOT NULL REFERENCES app.webhook_deliveries (id),
  attempt_no            integer NOT NULL CHECK (attempt_no >= 1),
  trigger               text NOT NULL CHECK (trigger IN ('AUTO', 'MANUAL')),
  destination_redacted  text,
  adapter               text CHECK (adapter IN ('generic', 'discord', 'slack')),
  request_body          jsonb,
  status_code           integer,
  response_excerpt      text CHECK (char_length(response_excerpt) <= 2048),
  error_code            text,
  error_message         text,
  duration_ms           integer,
  started_at            timestamptz NOT NULL DEFAULT now(),
  UNIQUE (delivery_id, attempt_no)
);

-- ---------------------------------------------------------------- job queue
CREATE TABLE app.job_queue (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  job_type          text NOT NULL CHECK (job_type IN ('PROCESS_SUBMISSION', 'PROCESS_BATCH_ROW', 'DELIVER_WEBHOOK')),
  submission_id     uuid REFERENCES app.submissions (id),
  batch_row_id      uuid REFERENCES app.batch_rows (id),
  delivery_id       uuid REFERENCES app.webhook_deliveries (id),
  trigger           text NOT NULL DEFAULT 'AUTO' CHECK (trigger IN ('AUTO', 'MANUAL', 'RECOVERY')),
  status            text NOT NULL DEFAULT 'QUEUED' CHECK (status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED')),
  attempt_count     integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
  max_attempts      integer NOT NULL CHECK (max_attempts >= 1),
  available_at      timestamptz NOT NULL DEFAULT now(),
  locked_by         text,
  locked_at         timestamptz,
  lease_expires_at  timestamptz,
  idempotency_key   text NOT NULL,
  last_error        text,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  CHECK (
    (job_type = 'PROCESS_SUBMISSION' AND submission_id IS NOT NULL AND batch_row_id IS NULL AND delivery_id IS NULL)
    OR (job_type = 'PROCESS_BATCH_ROW' AND batch_row_id IS NOT NULL AND delivery_id IS NULL)
    OR (job_type = 'DELIVER_WEBHOOK' AND delivery_id IS NOT NULL AND submission_id IS NULL AND batch_row_id IS NULL)
  ),
  CHECK (status <> 'RUNNING' OR (locked_by IS NOT NULL AND lease_expires_at IS NOT NULL))
);
CREATE INDEX job_queue_claim_idx ON app.job_queue (status, available_at);
CREATE INDEX job_queue_lease_idx ON app.job_queue (lease_expires_at) WHERE status = 'RUNNING';
CREATE UNIQUE INDEX job_queue_active_idempotency
  ON app.job_queue (idempotency_key) WHERE status IN ('QUEUED', 'RUNNING');
CREATE TRIGGER job_queue_touch BEFORE UPDATE ON app.job_queue
  FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();

-- ---------------------------------------------------------------- events and audit
CREATE TABLE app.audit_events (
  id               bigserial PRIMARY KEY,
  occurred_at      timestamptz NOT NULL DEFAULT now(),
  entity_type      text NOT NULL,
  entity_id        uuid,
  lead_id          uuid REFERENCES app.leads (id),
  pipeline_run_id  uuid REFERENCES app.pipeline_runs (id),
  batch_id         uuid REFERENCES app.batches (id),
  event_type       text NOT NULL,
  stage            text,
  outcome          text,
  correlation_id   text,
  request_id       text,
  metadata         jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX audit_events_lead_idx ON app.audit_events (lead_id, id);
CREATE INDEX audit_events_time_idx ON app.audit_events (occurred_at DESC);
CREATE INDEX audit_events_outcome_idx ON app.audit_events (outcome, occurred_at DESC);

-- Per-batch, gap-free, commit-ordered SSE sequence (C-09).
CREATE TABLE app.batch_events (
  batch_id    uuid NOT NULL REFERENCES app.batches (id),
  seq         bigint NOT NULL CHECK (seq >= 1),
  event_type  text NOT NULL CHECK (event_type IN (
                'batch.started', 'row.processing', 'row.completed', 'row.failed',
                'batch.progress', 'batch.completed', 'batch.error')),
  data        jsonb NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (batch_id, seq)
);

-- Allocates the next seq under the batches row lock held until the caller's transaction
-- commits, so concurrent writers to one batch commit in seq order and readers never skip.
CREATE OR REPLACE FUNCTION app.append_batch_event(p_batch_id uuid, p_event_type text, p_data jsonb)
RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
  v_seq bigint;
BEGIN
  UPDATE app.batches SET event_seq = event_seq + 1 WHERE id = p_batch_id RETURNING event_seq INTO v_seq;
  IF v_seq IS NULL THEN
    RAISE EXCEPTION 'batch % not found', p_batch_id USING ERRCODE = 'foreign_key_violation';
  END IF;
  INSERT INTO app.batch_events (batch_id, seq, event_type, data) VALUES (p_batch_id, v_seq, p_event_type, p_data);
  RETURN v_seq;
END
$$;

-- ---------------------------------------------------------------- worker bookkeeping
CREATE TABLE app.worker_runs (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  runner_ref         text,
  trigger            text,
  started_at         timestamptz NOT NULL DEFAULT now(),
  last_heartbeat_at  timestamptz NOT NULL DEFAULT now(),
  finished_at        timestamptz,
  jobs_succeeded     integer NOT NULL DEFAULT 0,
  jobs_failed        integer NOT NULL DEFAULT 0,
  exit_reason        text
);

CREATE TABLE app.worker_signals (
  id                smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  last_dispatch_at  timestamptz NOT NULL DEFAULT 'epoch'
);
INSERT INTO app.worker_signals (id) VALUES (1);

-- ---------------------------------------------------------------- privileges (§6.3)
GRANT USAGE ON SCHEMA app TO app_backend;

-- Mutable state tables.
GRANT SELECT, INSERT, UPDATE ON
  app.leads, app.batches, app.batch_rows, app.pipeline_runs, app.llm_provider_state,
  app.webhook_configs, app.webhook_deliveries, app.job_queue, app.worker_runs, app.worker_signals
TO app_backend;

-- Append-only history tables: no UPDATE, no DELETE (immutability enforced by the database).
GRANT SELECT, INSERT ON
  app.submissions, app.extraction_results, app.enrichment_results, app.llm_call_logs,
  app.review_versions, app.webhook_attempts, app.audit_events, app.batch_events
TO app_backend;

GRANT USAGE ON SEQUENCE app.audit_events_id_seq TO app_backend;
GRANT EXECUTE ON FUNCTION app.append_batch_event(uuid, text, jsonb) TO app_backend;

-- RLS as defense-in-depth: anon/authenticated get no policy (deny), the backend role is allowed.
DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'leads', 'batches', 'batch_rows', 'submissions', 'pipeline_runs', 'extraction_results',
    'enrichment_results', 'llm_call_logs', 'llm_provider_state', 'review_versions',
    'webhook_configs', 'webhook_deliveries', 'webhook_attempts', 'job_queue', 'audit_events',
    'batch_events', 'worker_runs', 'worker_signals'
  ] LOOP
    EXECUTE format('ALTER TABLE app.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY backend_all ON app.%I FOR ALL TO app_backend USING (true) WITH CHECK (true)', t);
  END LOOP;
END
$$;
