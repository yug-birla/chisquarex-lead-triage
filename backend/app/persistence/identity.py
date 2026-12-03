"""Runtime database identity verification (M14.1).

Migration 0001 creates ``app_backend`` as a NOLOGIN privilege group: it holds exactly the
grants and RLS policies the application needs (SELECT/INSERT/UPDATE on mutable tables,
SELECT/INSERT only on append-only history). The API and worker must log in as a dedicated
role that *inherits* ``app_backend`` (default name ``app_runtime``), never as ``postgres``:
the owner/superuser bypasses grants and RLS, which would silently disable the append-only
guarantees.

Every new pool connection is checked here before the application may use it, so queries can
never run on a connection whose identity differs from the verified one. Only role names and
boolean facts are reported; never passwords, hosts or connection strings.
"""

from __future__ import annotations

from dataclasses import dataclass

PRIVILEGE_GROUP = "app_backend"

# One round-trip. ``owns_app_objects`` is true if the role owns (or is a member of the owner
# of) the app schema or any relation in it: ownership would bypass grants and RLS.
_IDENTITY_SQL = """
SELECT current_user::text,
       session_user::text,
       r.rolsuper,
       r.rolbypassrls,
       r.rolcreaterole,
       r.rolcreatedb,
       EXISTS (SELECT 1 FROM pg_roles g WHERE g.rolname = %(group)s)
         AND pg_has_role(current_user, %(group)s, 'USAGE'),
       EXISTS (SELECT 1 FROM pg_namespace n
                WHERE n.nspname = 'app' AND pg_has_role(current_user, n.nspowner, 'USAGE'))
         OR EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                     WHERE n.nspname = 'app' AND pg_has_role(current_user, c.relowner, 'USAGE'))
  FROM pg_roles r
 WHERE r.rolname = current_user
"""


class RuntimeRoleError(RuntimeError):
    """The database connection does not run as the intended restricted runtime role."""


@dataclass(frozen=True)
class DbIdentity:
    expected: str | None
    current_user: str
    session_user: str
    superuser: bool
    bypass_rls: bool
    create_role: bool
    create_db: bool
    inherits_group: bool
    owns_app_objects: bool

    @property
    def problems(self) -> list[str]:
        if self.expected is None:
            return []
        found: list[str] = []
        if self.current_user != self.expected:
            found.append("unexpected_role")
        if self.session_user != self.current_user:
            found.append("role_switched")  # SET ROLE is not a substitute for a restricted login
        if self.superuser:
            found.append("superuser")
        if self.bypass_rls:
            found.append("bypassrls")
        if self.create_role:
            found.append("createrole")
        if self.create_db:
            found.append("createdb")
        if not self.inherits_group:
            found.append(f"not_inheriting_{PRIVILEGE_GROUP}")
        if self.owns_app_objects:
            found.append("owns_app_objects")
        return found

    @property
    def status(self) -> str:
        if self.expected is None:
            return "not_enforced"
        return "ok" if not self.problems else "rejected"

    def public(self) -> dict[str, object]:
        """Safe diagnostics for /api/ready and logs."""
        out: dict[str, object] = {
            "expected": self.expected,
            "actual": self.current_user,
            "status": self.status,
        }
        if self.problems:
            out["problems"] = self.problems
        return out


async def read_identity(conn, expected: str | None) -> DbIdentity:
    cur = await conn.execute(_IDENTITY_SQL, {"group": PRIVILEGE_GROUP})
    row = await cur.fetchone()
    if row is None:  # current_user always has a pg_roles row; defensive only
        raise RuntimeRoleError("could not read the database identity")
    return DbIdentity(expected, *(row[0], row[1]), *(bool(v) for v in row[2:]))
