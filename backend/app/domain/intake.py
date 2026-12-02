"""Validation of untrusted single-lead input (PS §2.1, plan §7.1).

Runs before any LLM or enrichment call. Order is fixed so that ``raw_text`` errors take
precedence, matching the PS requirement: 400 when raw_text is missing, empty or not a string.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

Source = Literal["email", "form", "dm", "transcript"]
ALLOWED_SOURCES: tuple[str, ...] = ("email", "form", "dm", "transcript")
RAW_TEXT_MAX_CHARS = 10_000
EXTERNAL_ID_MAX_CHARS = 128


class IntakeValidationError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 400, details: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details


@dataclass(frozen=True)
class IntakeRequest:
    source: Source
    raw_text: str  # preserved exactly as received
    external_id: str | None


def validate_intake(payload: Any) -> IntakeRequest:
    if not isinstance(payload, dict):
        raise IntakeValidationError("INVALID_JSON", "Request body must be a JSON object.")

    raw_text = payload.get("raw_text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise IntakeValidationError("INVALID_RAW_TEXT", "raw_text must be a non-empty string.")
    if len(raw_text.strip()) > RAW_TEXT_MAX_CHARS:
        raise IntakeValidationError(
            "RAW_TEXT_TOO_LONG",
            f"raw_text must be at most {RAW_TEXT_MAX_CHARS} characters.",
            http_status=413,
        )

    source = payload.get("source")
    normalized_source = source.strip().lower() if isinstance(source, str) else None
    if normalized_source not in ALLOWED_SOURCES:
        raise IntakeValidationError(
            "INVALID_SOURCE",
            f"source must be one of: {', '.join(ALLOWED_SOURCES)}.",
            details={"allowed": list(ALLOWED_SOURCES)},
        )

    external_id = payload.get("external_id")
    if external_id is not None:
        if not isinstance(external_id, str):
            raise IntakeValidationError("INVALID_EXTERNAL_ID", "external_id must be a string.")
        external_id = external_id.strip() or None
        if external_id is not None and (
            len(external_id) > EXTERNAL_ID_MAX_CHARS or not external_id.isprintable()
        ):
            raise IntakeValidationError(
                "INVALID_EXTERNAL_ID",
                f"external_id must be printable and at most {EXTERNAL_ID_MAX_CHARS} characters.",
            )

    return IntakeRequest(source=normalized_source, raw_text=raw_text, external_id=external_id)
