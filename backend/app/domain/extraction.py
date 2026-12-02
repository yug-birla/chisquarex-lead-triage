"""LLM extraction contract and backend validation (PS §2.2, plan §9, AD-26).

Pipeline:
1. ``parse_model_output(text)`` -> strict JSON + schema validation of the model envelope
   ``{"extracted": ExtractionV1, "signals": Signals}``. Any failure raises
   ``ExtractionValidationError`` with a category (INVALID_JSON / SCHEMA_INVALID) so the gateway
   can retry or fall back. Unvalidated output never leaves this module.
2. ``normalize_extraction(envelope, raw_text)`` -> deterministic, recorded normalizations:
   anti-hallucination guards (I-06) and ``missing_fields`` recomputation (I-05).
3. ``build_fallback_extraction(...)`` -> safe, schema-valid object when providers are exhausted.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from email_validator import EmailNotValidError, validate_email
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.domain.domains import domain_display_forms, normalize_domain
from app.domain.free_email import is_free_email_domain

SCHEMA_VERSION = "extraction.v1"

Intent = Literal["SALES", "PARTNERSHIP", "SUPPORT", "SPAM", "UNKNOWN"]
Urgency = Literal["HIGH", "MEDIUM", "LOW"]
FactField = Literal["contact_name", "email", "company_name", "company_domain", "budget"]

# Canonical order of nullable factual fields (I-05).
NULLABLE_FACT_FIELDS: tuple[str, ...] = (
    "contact_name",
    "email",
    "company_name",
    "company_domain",
    "budget",
)
FIELD_MAX_CHARS = 300
SUMMARY_MAX_CHARS = 1000

ShortText = Annotated[str, Field(max_length=FIELD_MAX_CHARS)]


class ExtractionV1(BaseModel):
    """The PS ``extracted`` object. Strict: no extra keys, no type coercion."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    contact_name: ShortText | None
    email: ShortText | None
    company_name: ShortText | None
    company_domain: ShortText | None
    intent: Intent
    urgency: Urgency
    budget: ShortText | None
    summary: Annotated[str, Field(max_length=SUMMARY_MAX_CHARS)]
    confidence_score: Annotated[float, Field(ge=0.0, le=1.0)]
    missing_fields: list[FactField]

    @field_validator("contact_name", "email", "company_name", "company_domain", "budget")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = " ".join(value.split())
        return value or None

    @field_validator("summary")
    @classmethod
    def _summary_not_blank(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("summary must be a non-empty string")
        return value

    @field_validator("confidence_score", mode="before")
    @classmethod
    def _reject_bool(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("confidence_score must be a number, not a boolean")
        return value


class Signals(BaseModel):
    """Internal auxiliary facts used only by triage rule T2 (I-04). Not part of the PS response."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    actionable_business_request: bool


class ModelEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    extracted: ExtractionV1
    signals: Signals


class ExtractionValidationError(Exception):
    """Model output could not be accepted. ``category`` drives retry/fallback decisions."""

    def __init__(self, category: Literal["INVALID_JSON", "SCHEMA_INVALID"], errors: list[str]):
        super().__init__(f"{category}: {'; '.join(errors)}")
        self.category = category
        self.errors = errors


def parse_model_output(text: str) -> ModelEnvelope:
    """Parse and strictly validate raw model text. Tolerates a single surrounding code fence."""
    candidate = _strip_code_fence(text)
    try:
        data = json.loads(candidate)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ExtractionValidationError("INVALID_JSON", [str(exc)]) from exc
    if not isinstance(data, dict):
        raise ExtractionValidationError("INVALID_JSON", ["top-level JSON value must be an object"])
    try:
        # JSON-mode validation: strict types, but string values may populate Literal fields.
        return ModelEnvelope.model_validate_json(json.dumps(data), strict=True)
    except ValidationError as exc:
        raise ExtractionValidationError("SCHEMA_INVALID", _format_errors(exc)) from exc


@dataclass(frozen=True)
class Normalization:
    field: str
    code: str
    original: Any
    normalized: Any

    def as_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "code": self.code,
            "original": self.original,
            "normalized": self.normalized,
        }


@dataclass(frozen=True)
class NormalizedExtraction:
    extraction: ExtractionV1
    signals: Signals | None
    outcome: Literal["VALID", "FALLBACK"]
    normalizations: list[Normalization] = field(default_factory=list)


def normalize_extraction(envelope: ModelEnvelope, raw_text: str) -> NormalizedExtraction:
    """Apply deterministic guards; every change is recorded, never silent."""
    ext = envelope.extracted
    notes: list[Normalization] = []
    source = raw_text.casefold()

    email = ext.email
    if email is not None:
        email, code = _normalize_email(email)
        if code:
            notes.append(Normalization("email", code, ext.email, None))
            email = None
        elif email.casefold() not in source:
            notes.append(Normalization("email", "EMAIL_NOT_IN_SOURCE", ext.email, None))
            email = None
        elif email != ext.email:
            notes.append(Normalization("email", "EMAIL_NORMALIZED", ext.email, email))

    domain = ext.company_domain
    if domain is not None:
        normalized = normalize_domain(domain)
        email_domain = email.rsplit("@", 1)[1] if email else None
        if normalized is None:
            notes.append(Normalization("company_domain", "DOMAIN_INVALID", domain, None))
        elif is_free_email_domain(normalized):
            notes.append(
                Normalization("company_domain", "DOMAIN_IS_FREE_EMAIL_PROVIDER", domain, None)
            )
            normalized = None
        elif normalized != email_domain and not any(
            form.casefold() in source for form in domain_display_forms(normalized)
        ):
            notes.append(Normalization("company_domain", "DOMAIN_NOT_IN_SOURCE", domain, None))
            normalized = None
        elif normalized != domain:
            notes.append(Normalization("company_domain", "DOMAIN_NORMALIZED", domain, normalized))
        domain = normalized

    values = {
        "contact_name": ext.contact_name,
        "email": email,
        "company_name": ext.company_name,
        "company_domain": domain,
        "budget": ext.budget,
    }
    missing = [name for name in NULLABLE_FACT_FIELDS if values[name] is None]
    if list(ext.missing_fields) != missing:
        notes.append(
            Normalization(
                "missing_fields", "MISSING_FIELDS_RECOMPUTED", ext.missing_fields, missing
            )
        )

    result = ext.model_copy(update={**values, "missing_fields": missing})
    return NormalizedExtraction(
        extraction=result, signals=envelope.signals, outcome="VALID", normalizations=notes
    )


def build_fallback_extraction(
    attempts: int, last_error_category: str | None
) -> NormalizedExtraction:
    """Schema-valid, fact-free extraction used when no provider produced a valid response."""
    reason = f" (last error: {last_error_category})" if last_error_category else ""
    summary = (
        f"Automated extraction failed after {attempts} attempt(s){reason}. "
        "No facts were extracted; manual review required."
    )
    extraction = ExtractionV1(
        contact_name=None,
        email=None,
        company_name=None,
        company_domain=None,
        intent="UNKNOWN",
        urgency="LOW",
        budget=None,
        summary=summary,
        confidence_score=0.0,
        missing_fields=list(NULLABLE_FACT_FIELDS),
    )
    return NormalizedExtraction(extraction=extraction, signals=None, outcome="FALLBACK")


def normalize_email(value: str) -> str | None:
    """Public helper for human-edited emails (review): syntax + lowercase, no source check."""
    email, code = _normalize_email(value)
    return None if code else email


def _normalize_email(value: str) -> tuple[str, str | None]:
    candidate = value.strip()
    try:
        info = validate_email(candidate, check_deliverability=False)
    except EmailNotValidError:
        return candidate, "EMAIL_INVALID_SYNTAX"
    return info.normalized.lower(), None


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        inner = stripped[3:-3]
        newline = inner.find("\n")
        if newline != -1 and inner[:newline].strip().isalpha():
            inner = inner[newline + 1 :]
        return inner.strip()
    return stripped


def _format_errors(exc: ValidationError) -> list[str]:
    return [
        f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
        for err in exc.errors(include_url=False)
    ]
