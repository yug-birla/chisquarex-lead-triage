-- 0004: public evaluation workspace support (M15.1). Schema only, no data is created here.
--
-- The assignment's no-login evaluation mode is served from exactly one dedicated workspace of
-- kind 'evaluation'. The API binds every anonymous request to it server-side; the anonymous
-- client never names a workspace. That workspace is provisioned by an explicit owner step
-- (docs/sql/m15_1_provision_evaluation_workspace.sql), never by this migration, so applying
-- 0004 to production creates no public workspace by itself.
--
-- Tenant isolation is unchanged: anonymous requests run as app_runtime under the same RLS
-- policies, scoped to the evaluation workspace id. No policy is relaxed by this migration.

ALTER TABLE app.workspaces
  ADD COLUMN kind text NOT NULL DEFAULT 'customer'
  CHECK (kind IN ('customer', 'legacy', 'evaluation'));

-- The member-less workspace created by 0003 for pre-tenancy rows. It must never become the
-- evaluation workspace, and it stays invisible until an owner explicitly adopts it.
UPDATE app.workspaces w SET kind = 'legacy'
 WHERE w.name = 'Legacy (pre-tenancy data)'
   AND NOT EXISTS (SELECT 1 FROM app.workspace_members m WHERE m.workspace_id = w.id);

-- At most one evaluation workspace per database.
CREATE UNIQUE INDEX workspaces_single_evaluation ON app.workspaces ((kind)) WHERE kind = 'evaluation';

-- Memberships exist only in customer workspaces. Nobody can join the shared evaluation
-- workspace (so it can never carry owner powers or become a path to customer data), and the
-- legacy workspace can only be adopted by an owner who first reclassifies it (documented).
CREATE FUNCTION app.workspace_members_customer_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, app AS $$
BEGIN
  IF (SELECT kind FROM app.workspaces WHERE id = NEW.workspace_id) IS DISTINCT FROM 'customer' THEN
    RAISE EXCEPTION 'workspace % does not accept members', NEW.workspace_id
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER workspace_members_customer_only
  BEFORE INSERT OR UPDATE ON app.workspace_members
  FOR EACH ROW EXECUTE FUNCTION app.workspace_members_customer_only();

-- Invites can only be created for customer workspaces either.
CREATE FUNCTION app.workspace_invites_customer_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, app AS $$
BEGIN
  IF (SELECT kind FROM app.workspaces WHERE id = NEW.workspace_id) IS DISTINCT FROM 'customer' THEN
    RAISE EXCEPTION 'workspace % does not accept invites', NEW.workspace_id
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER workspace_invites_customer_only
  BEFORE INSERT OR UPDATE ON app.workspace_invites
  FOR EACH ROW EXECUTE FUNCTION app.workspace_invites_customer_only();

-- Trusted lookup used by the API before any workspace context exists (anonymous requests).
-- Returns only the id of the single evaluation workspace, or NULL when none is provisioned.
CREATE FUNCTION app.evaluation_workspace_id() RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, app AS $$
  SELECT id FROM app.workspaces WHERE kind = 'evaluation'
$$;
REVOKE ALL ON FUNCTION app.evaluation_workspace_id() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.evaluation_workspace_id() TO app_backend;
