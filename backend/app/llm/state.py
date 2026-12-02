"""Credential cooldown/disable state shared by the API and worker (``llm_provider_state``)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from app.persistence.db import Database


@dataclass(frozen=True)
class CredentialState:
    cooldown_until: datetime | None = None
    cooldown_reason: str | None = None
    disabled_reason: str | None = None

    def eligible(self, now: datetime) -> bool:
        if self.disabled_reason:
            return False
        return self.cooldown_until is None or self.cooldown_until <= now


class CredentialStateStore(Protocol):
    async def load(self, provider: str, alias: str) -> CredentialState: ...
    async def set_cooldown(
        self, provider: str, alias: str, until: datetime, reason: str
    ) -> None: ...
    async def disable(self, provider: str, alias: str, reason: str) -> None: ...


class InMemoryCredentialStateStore:
    """Process-local store (tests, and a degraded mode if the DB is unavailable)."""

    def __init__(self) -> None:
        self._states: dict[tuple[str, str], CredentialState] = {}

    async def load(self, provider: str, alias: str) -> CredentialState:
        return self._states.get((provider, alias), CredentialState())

    async def set_cooldown(self, provider: str, alias: str, until: datetime, reason: str) -> None:
        current = self._states.get((provider, alias), CredentialState())
        self._states[(provider, alias)] = CredentialState(until, reason, current.disabled_reason)

    async def disable(self, provider: str, alias: str, reason: str) -> None:
        current = self._states.get((provider, alias), CredentialState())
        self._states[(provider, alias)] = CredentialState(
            current.cooldown_until, current.cooldown_reason, reason
        )


class PostgresCredentialStateStore:
    """Durable store so a cooldown observed by the worker also protects the API, and vice versa.

    A config change (new key) is handled by an operator clearing ``disabled_reason``; the alias,
    never the key, is the identifier.
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    async def load(self, provider: str, alias: str) -> CredentialState:
        async with self._db.connection() as conn:
            cur = await conn.execute(
                "SELECT cooldown_until, cooldown_reason, disabled_reason"
                " FROM app.llm_provider_state WHERE provider = %s AND credential_alias = %s",
                (provider, alias),
            )
            row = await cur.fetchone()
        return CredentialState(*row) if row else CredentialState()

    async def set_cooldown(self, provider: str, alias: str, until: datetime, reason: str) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                "INSERT INTO app.llm_provider_state"
                " (provider, credential_alias, cooldown_until, cooldown_reason, updated_at)"
                " VALUES (%s, %s, %s, %s, now())"
                " ON CONFLICT (provider, credential_alias) DO UPDATE SET"
                " cooldown_until = GREATEST(app.llm_provider_state.cooldown_until,"
                " EXCLUDED.cooldown_until),"
                " cooldown_reason = EXCLUDED.cooldown_reason, updated_at = now()",
                (provider, alias, until, reason),
            )

    async def disable(self, provider: str, alias: str, reason: str) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                "INSERT INTO app.llm_provider_state"
                " (provider, credential_alias, disabled_reason, updated_at)"
                " VALUES (%s, %s, %s, now())"
                " ON CONFLICT (provider, credential_alias) DO UPDATE SET"
                " disabled_reason = EXCLUDED.disabled_reason, updated_at = now()",
                (provider, alias, reason),
            )
