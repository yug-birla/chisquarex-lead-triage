"""Human review edits: validation, missing_fields recomputation and change sets (plan §7.5).

Pure functions, no I/O. The reviewer may edit the eight fields in ``EDITABLE_FIELDS``;
``confidence_score`` stays the AI's value and ``missing_fields`` is always recomputed.
Edited values pass the same validators as model output (``ExtractionV1``) plus email syntax and
domain normalization. The "appears in the source text" guard does not apply to human input.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from app.domain.domains import normalize_domain
from app.domain.extraction import NULLABLE_FACT_FIELDS, ExtractionV1, normalize_email
from app.domain.free_email import is_free_email_domain

EDITABLE_FIELDS: tuple[str, ...] = (
    "contact_name",
    "email",
    "company_name",
    "company_domain",
    "intent",
    "urgency",
    "budget",
    "summary",
)
NOT_EDITABLE: tuple[str, ...] = ("confidence_score", "missing_fields")
# Fields whose enrichment evidence came from the AI value; a human correction is not re-verified.
ENRICHMENT_BACKED_FIELDS: tuple[str, ...] = ("email", "company_domain")
ACTIONS: tuple[str, ...] = ("APPROVE", "REJECT")
REVIEWER_LABEL_MAX = 80
DEFAULT_REVIEWER_LABEL = "Evaluator"


class ReviewFieldError(Exception):
    """Edited fields failed validation. ``errors`` maps field name -> message."""

    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = errors


@dataclass(frozen=True)
class ReviewedFields:
    final: dict[str, Any]  # full validated ExtractionV1 dict
    changes: list[dict[str, Any]]  # [{field, before, after}] in EDITABLE_FIELDS order
    unverified_fields: list[str]  # human-corrected fields that enrichment never checked

    @property
    def changed_fields(self) -> list[str]:
        return [c["field"] for c in self.changes]


def apply_edits(base: dict[str, Any], edited: dict[str, Any] | None) -> ReviewedFields:
    """Validate ``edited`` against ``base`` (the current final extraction) and return the result.

    Raises ``ReviewFieldError`` for unknown, forbidden or invalid fields. Values equal to the base
    value are not reported as changes.
    """
    edited = edited or {}
    if not isinstance(edited, dict):
        raise ReviewFieldError({"edited_fields": "must be an object"})
    errors: dict[str, str] = {}
    for name in edited:
        if name in NOT_EDITABLE:
            errors[name] = "is computed and cannot be edited by a reviewer"
        elif name not in EDITABLE_FIELDS:
            errors[name] = "is not an editable field"

    values = {k: base.get(k) for k in EDITABLE_FIELDS}
    for name in EDITABLE_FIELDS:
        if name not in edited or name in errors:
            continue
        value = edited[name]
        if value is not None and not isinstance(value, str):
            errors[name] = "must be a string or null"
            continue
        if isinstance(value, str):
            value = " ".join(value.split()) or None
        if name == "email" and value is not None:
            email = normalize_email(value)
            if email is None:
                errors[name] = "is not a valid email address"
                continue
            value = email
        elif name == "company_domain" and value is not None:
            domain = normalize_domain(value)
            if domain is None:
                errors[name] = "is not a valid domain name"
                continue
            if is_free_email_domain(domain):
                errors[name] = "is a free email provider, not a company domain"
                continue
            value = domain
        elif name in ("intent", "urgency") and value is not None:
            value = value.upper()
        values[name] = value

    if errors:
        raise ReviewFieldError(errors)

    missing = [f for f in NULLABLE_FACT_FIELDS if values[f] is None]
    candidate = {
        **values,
        "confidence_score": float(base.get("confidence_score") or 0.0),
        "missing_fields": missing,
    }
    try:
        final = ExtractionV1.model_validate(candidate, strict=False).model_dump()
    except ValidationError as exc:
        raise ReviewFieldError(
            {
                ".".join(str(p) for p in err["loc"]) or "edited_fields": err["msg"]
                for err in exc.errors()
            }
        ) from exc

    changes = [
        {"field": f, "before": base.get(f), "after": final[f]}
        for f in EDITABLE_FIELDS
        if base.get(f) != final[f]
    ]
    unverified = [c["field"] for c in changes if c["field"] in ENRICHMENT_BACKED_FIELDS]
    return ReviewedFields(final=final, changes=changes, unverified_fields=unverified)


def clean_reviewer_label(value: Any) -> str:
    if value is None:
        return DEFAULT_REVIEWER_LABEL
    if not isinstance(value, str):
        raise ReviewFieldError({"reviewer_label": "must be a string"})
    label = " ".join(value.split())
    if not label:
        return DEFAULT_REVIEWER_LABEL
    if len(label) > REVIEWER_LABEL_MAX:
        raise ReviewFieldError({"reviewer_label": f"must be at most {REVIEWER_LABEL_MAX} chars"})
    return label
