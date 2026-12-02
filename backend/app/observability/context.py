"""Per-request correlation context."""

from __future__ import annotations

import re
import uuid
from contextvars import ContextVar

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

_VALID_INCOMING_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


def new_request_id() -> str:
    return f"req_{uuid.uuid4().hex}"


def accept_or_create_request_id(incoming: str | None) -> str:
    """Reuse a well-formed caller-supplied ID (for cross-system tracing), else generate one."""
    if incoming and _VALID_INCOMING_ID.match(incoming):
        return incoming
    return new_request_id()


def current_request_id() -> str | None:
    return request_id_var.get()
