-- M15.1: give the pre-tenancy "Legacy" workspace an authorised owner. Run as the schema OWNER,
-- only after that person has a real, email-confirmed Supabase Auth account and the data owner
-- has approved that they may see the legacy leads. NOT for the public evaluation workspace.
--
-- 1. Look up the account's id (Supabase dashboard -> Authentication -> Users, or as owner:
--      SELECT id, email, email_confirmed_at FROM auth.users WHERE email = '<their email>';)
--    Locally there is no auth schema: use the `sub` of the account's verified token.
-- 2. Run with the two values bound, e.g.:
--      psql "<owner connection>" -v ON_ERROR_STOP=1 \
--           -v owner_id=<uuid> -v owner_email=<email> -f docs/sql/m15_1_adopt_legacy_workspace.sql
--
-- Atomic: reclassifies exactly one member-less legacy workspace to 'customer' and adds the owner
-- in the same transaction (the 0004 trigger only admits members to customer workspaces). It
-- fails, changing nothing, if there is no such workspace or it already has members.
BEGIN;

DO $$
BEGIN
  IF (SELECT count(*) FROM app.workspaces w
       WHERE w.kind = 'legacy'
         AND NOT EXISTS (SELECT 1 FROM app.workspace_members m WHERE m.workspace_id = w.id)) <> 1 THEN
    RAISE EXCEPTION 'expected exactly one member-less legacy workspace';
  END IF;
END
$$;

SELECT id AS legacy_id FROM app.workspaces WHERE kind = 'legacy' \gset

UPDATE app.workspaces SET kind = 'customer', name = 'Legacy data (adopted)'
 WHERE id = :'legacy_id';

INSERT INTO app.workspace_members (workspace_id, user_id, role, email)
VALUES (:'legacy_id', :'owner_id'::uuid, 'owner', :'owner_email');

-- The workspace already has its webhook_configs row from 0003 if a destination was set;
-- otherwise create the default one ensure_user_workspace would have made.
INSERT INTO app.webhook_configs (workspace_id, url, enabled) VALUES (:'legacy_id', NULL, true)
ON CONFLICT (workspace_id) DO NOTHING;

SELECT w.id, w.name, w.kind, m.user_id, m.role,
       (SELECT count(*) FROM app.leads l WHERE l.workspace_id = w.id) AS leads
  FROM app.workspaces w JOIN app.workspace_members m ON m.workspace_id = w.id
 WHERE w.id = :'legacy_id';

COMMIT;
