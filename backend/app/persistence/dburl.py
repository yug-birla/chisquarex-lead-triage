"""Database URL safety checks.

Supabase Free direct connections (db.<ref>.supabase.co) are IPv6-only, while Render and
GitHub-hosted runners are IPv4-only. Deployed processes must therefore use the shared
Supavisor *session* pooler (owner correction C-4). Transaction mode (port 6543) is rejected
because the worker relies on session-scoped behaviour (advisory locks, prepared statements).
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

_DIRECT_SUPABASE_HOST = re.compile(r"^db\.[a-z0-9]+\.supabase\.co$", re.IGNORECASE)
_POOLER_HOST_SUFFIX = ".pooler.supabase.com"
SESSION_POOLER_PORT = 5432
TRANSACTION_POOLER_PORT = 6543


class UnsafeDatabaseUrlError(ValueError):
    """Raised when a database URL would not work, or is not allowed, in the deployed topology."""


def validate_database_url(url: str, app_env: str) -> str:
    """Return ``url`` unchanged if allowed for ``app_env``; raise otherwise.

    Rules (only enforced for ``prod``; dev/test may point at local PostgreSQL):
    - never the IPv6-only Supabase direct host;
    - Supabase pooler hosts must use the session port (5432), not transaction mode (6543).
    """
    parts = urlsplit(url)
    if parts.scheme not in {"postgresql", "postgres"}:
        raise UnsafeDatabaseUrlError("DATABASE_URL must use the postgresql:// scheme")
    host = (parts.hostname or "").lower()
    if not host:
        raise UnsafeDatabaseUrlError("DATABASE_URL has no host")
    if app_env != "prod":
        return url

    if _DIRECT_SUPABASE_HOST.match(host):
        raise UnsafeDatabaseUrlError(
            "Supabase direct connection host is IPv6-only; use the Supavisor session pooler "
            "(aws-<n>-<region>.pooler.supabase.com:5432)"
        )
    if host.endswith(_POOLER_HOST_SUFFIX):
        port = parts.port or SESSION_POOLER_PORT
        if port != SESSION_POOLER_PORT:
            raise UnsafeDatabaseUrlError(
                f"Supabase pooler must be used in session mode (port {SESSION_POOLER_PORT}), "
                f"not port {port}"
            )
    return url


def redact_database_url(url: str) -> str:
    """Render a URL for logs without its password."""
    parts = urlsplit(url)
    if parts.password is None:
        return url
    netloc = parts.netloc.replace(f":{parts.password}@", ":***@", 1)
    return parts._replace(netloc=netloc).geturl()
