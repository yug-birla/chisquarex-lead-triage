-- M15.1: provision the public evaluation workspace. Run as the schema OWNER (not app_runtime),
-- once per database, after migration 0004. Idempotent: re-running changes nothing.
--
--   psql "<owner connection>" -v ON_ERROR_STOP=1 -f docs/sql/m15_1_provision_evaluation_workspace.sql
--
-- It creates one empty workspace of kind 'evaluation' and its (disabled, unset) webhook row.
-- It copies no data. Anything later stored there is visible to every anonymous visitor.
BEGIN;

INSERT INTO app.workspaces (name, kind)
SELECT 'Public evaluation workspace', 'evaluation'
 WHERE NOT EXISTS (SELECT 1 FROM app.workspaces WHERE kind = 'evaluation');

INSERT INTO app.webhook_configs (workspace_id, url, enabled)
SELECT id, NULL, true FROM app.workspaces WHERE kind = 'evaluation'
ON CONFLICT (workspace_id) DO NOTHING;

SELECT id, name, kind,
       (SELECT count(*) FROM app.workspace_members m WHERE m.workspace_id = w.id) AS members
  FROM app.workspaces w WHERE kind = 'evaluation';

COMMIT;
