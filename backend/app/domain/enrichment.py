"""PS-shaped enrichment summary (PS §2.1 response, plan §12, C-10 null semantics).

``None`` means the check was not applicable / not attempted, or its result is unknown
(e.g. DNS timeout). ``False`` means the check ran and the negative result is known.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class EnrichmentSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    domain_valid: bool | None = None
    is_free_email: bool | None = None
    website_live: bool | None = None
    website_status_code: int | None = None
    website_title: str | None = None
    enrichment_errors: list[str] = Field(default_factory=list)
    # Not part of the PS response; used for routing-reason wording only.
    email_domain: str | None = Field(default=None, exclude=True)
