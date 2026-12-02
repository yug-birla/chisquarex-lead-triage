"""Append-only audit events (AD-30). Metadata is redacted before it is stored."""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from app.observability.context import current_request_id
from app.observability.logging import redact_value


async def write_audit(
    conn: AsyncConnection,
    event_type: str,
    *,
    entity_type: str,
    entity_id: Any = None,
    lead_id: Any = None,
    pipeline_run_id: Any = None,
    batch_id: Any = None,
    stage: str | None = None,
    outcome: str | None = None,
    correlation_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    await conn.execute(
        "INSERT INTO app.audit_events (entity_type, entity_id, lead_id, pipeline_run_id,"
        " batch_id, event_type, stage, outcome, correlation_id, request_id, metadata)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            entity_type,
            entity_id,
            lead_id,
            pipeline_run_id,
            batch_id,
            event_type,
            stage,
            outcome,
            correlation_id,
            current_request_id(),
            Jsonb(redact_value("metadata", metadata or {})),
        ),
    )
