"""Forward-only SQL migration runner.

Migrations are ``NNNN_name.sql`` files in ``backend/migrations`` (the schema source of truth,
blueprint §12.3). Each file runs in its own transaction and is recorded with a checksum in
``app.schema_migrations``. A changed checksum for an applied file is an error, not a silent
re-run. A PostgreSQL advisory lock serialises concurrent runners.

Usage: ``python -m app.persistence.migrate [--database-url URL] [--dir PATH]``
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import psycopg

from app.persistence.dburl import redact_database_url, validate_database_url

DEFAULT_MIGRATIONS_DIR = Path(
    os.environ.get("MIGRATIONS_DIR") or Path(__file__).resolve().parents[2] / "migrations"
)
_FILENAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
_ADVISORY_LOCK_KEY = 0x4C454144  # arbitrary constant ("LEAD")


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    version: str
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


def load_migrations(directory: Path = DEFAULT_MIGRATIONS_DIR) -> list[Migration]:
    migrations: list[Migration] = []
    seen: set[str] = set()
    for path in sorted(directory.glob("*.sql")):
        match = _FILENAME.match(path.name)
        if not match:
            raise MigrationError(f"invalid migration filename: {path.name}")
        version = match.group(1)
        if version in seen:
            raise MigrationError(f"duplicate migration version {version}")
        seen.add(version)
        sql = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        migrations.append(Migration(version=version, name=path.name, sql=sql))
    if not migrations:
        raise MigrationError(f"no migrations found in {directory}")
    return migrations


_BOOTSTRAP_SQL = """
CREATE SCHEMA IF NOT EXISTS app;
CREATE TABLE IF NOT EXISTS app.schema_migrations (
  version     text PRIMARY KEY,
  name        text NOT NULL,
  checksum    char(64) NOT NULL,
  applied_at  timestamptz NOT NULL DEFAULT now()
);
"""


def apply_migrations(conn: psycopg.Connection, migrations: list[Migration]) -> list[str]:
    """Apply pending migrations on an autocommit connection; return applied versions."""
    if not conn.autocommit:
        raise MigrationError("apply_migrations requires an autocommit connection")
    conn.execute("SELECT pg_advisory_lock(%s)", (_ADVISORY_LOCK_KEY,))
    try:
        conn.execute(_BOOTSTRAP_SQL)
        applied = {
            row[0]: row[1]
            for row in conn.execute("SELECT version, checksum FROM app.schema_migrations")
        }
        newly_applied: list[str] = []
        for migration in migrations:
            recorded = applied.get(migration.version)
            if recorded is not None:
                if recorded != migration.checksum:
                    raise MigrationError(
                        f"checksum mismatch for applied migration {migration.name}; "
                        "write a new migration instead of editing an applied one"
                    )
                continue
            with conn.transaction():
                conn.execute(migration.sql)
                conn.execute(
                    "INSERT INTO app.schema_migrations (version, name, checksum) "
                    "VALUES (%s, %s, %s)",
                    (migration.version, migration.name, migration.checksum),
                )
            newly_applied.append(migration.version)
        return newly_applied
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (_ADVISORY_LOCK_KEY,))


def pending_versions(conn: psycopg.Connection, migrations: list[Migration]) -> list[str]:
    """Versions not yet applied (used by the readiness probe)."""
    exists = conn.execute("SELECT to_regclass('app.schema_migrations') IS NOT NULL").fetchone()
    if not exists or not exists[0]:
        return [m.version for m in migrations]
    applied = {row[0] for row in conn.execute("SELECT version FROM app.schema_migrations")}
    return [m.version for m in migrations if m.version not in applied]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    parser.add_argument("--dir", type=Path, default=DEFAULT_MIGRATIONS_DIR)
    args = parser.parse_args(argv)
    if not args.database_url:
        parser.error("DATABASE_URL is not set")
    url = validate_database_url(args.database_url, os.environ.get("APP_ENV", "dev"))
    migrations = load_migrations(args.dir)
    with psycopg.connect(url, autocommit=True) as conn:
        applied = apply_migrations(conn, migrations)
    target = redact_database_url(url)
    print(f"applied {applied or 'nothing'} to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
