"""Typed per-check results; persisted to ``enrichment_results`` and summarized for the PS."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

CheckStatus = Literal["OK", "NEGATIVE", "ERROR", "SKIPPED", "BLOCKED"]


@dataclass(frozen=True)
class EnrichmentIssue:
    check: Literal["email_domain", "website"]
    code: str
    message: str

    def as_text(self) -> str:
        """PS ``enrichment_errors`` element (I-08)."""
        return f"{self.check}: {self.code} - {self.message}"

    def as_dict(self) -> dict[str, str]:
        return {"check": self.check, "code": self.code, "message": self.message}


@dataclass(frozen=True)
class EmailDomainResult:
    status: CheckStatus
    domain: str | None = None
    domain_valid: bool | None = None
    is_free_email: bool | None = None
    mx_hosts: list[str] = field(default_factory=list)
    issues: list[EnrichmentIssue] = field(default_factory=list)
    duration_ms: int = 0


@dataclass(frozen=True)
class WebsiteResult:
    status: CheckStatus
    domain: str | None = None
    website_live: bool | None = None
    status_code: int | None = None
    title: str | None = None
    final_url: str | None = None
    issues: list[EnrichmentIssue] = field(default_factory=list)
    duration_ms: int = 0
