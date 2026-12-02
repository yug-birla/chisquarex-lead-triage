"""Canonical outbound webhook payload, schema 1.0 (plan §10.1).

The snapshot is taken when the delivery is created; retries resend the same snapshot.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

SCHEMA_VERSION = "1.0"
EventType = Literal["lead.qualified", "lead.approved"]


def build_payload(
    *,
    delivery_id: str,
    event_type: EventType,
    occurred_at: datetime,
    lead_id: str,
    status: str,
    source: str,
    external_id: str | None,
    raw_text: str,
    extracted: dict[str, Any],
    enrichment: dict[str, Any],
    routing_reason: str,
    review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "event_id": delivery_id,
        "event_type": event_type,
        "schema_version": SCHEMA_VERSION,
        "occurred_at": occurred_at.isoformat(),
        "lead": {
            "lead_id": lead_id,
            "status": status,
            "source": source,
            "external_id": external_id,
            "raw_text": raw_text,
            "extracted": extracted,
            "enrichment": enrichment,
            "routing_reason": routing_reason,
            "review": review,
        },
    }


def qualified_idempotency_key(lead_id: str, pipeline_run_id: str) -> str:
    return f"lead:{lead_id}:qualified:{pipeline_run_id}"


def approved_idempotency_key(lead_id: str, review_version_id: str) -> str:
    return f"lead:{lead_id}:approved:{review_version_id}"
