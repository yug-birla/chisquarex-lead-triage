-- 0002: let the restricted runtime login (a member of app_backend) run the readiness probe.
-- /api/ready compares app.schema_migrations against the bundled migration files; without this
-- grant a non-owner runtime role can never report ready (found in M14.1). Read-only: the
-- runtime role must never record or alter migrations; those run as the schema owner.
GRANT SELECT ON app.schema_migrations TO app_backend;
