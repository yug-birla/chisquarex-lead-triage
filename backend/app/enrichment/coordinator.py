"""Runs both enrichment checks concurrently and independently (AD-09).

One check failing (even with an unexpected exception) never cancels or hides the other.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from app.domain.enrichment import EnrichmentSummary
from app.domain.extraction import ExtractionV1
from app.enrichment.email_domain import MxResolver, check_email_domain
from app.enrichment.types import EmailDomainResult, EnrichmentIssue, WebsiteResult
from app.enrichment.website import WEBSITE_BUDGET_S, check_website
from app.security.http_client import SecureHttpClient

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EnrichmentOutcome:
    email: EmailDomainResult
    website: WebsiteResult

    @property
    def summary(self) -> EnrichmentSummary:
        issues = [*self.email.issues, *self.website.issues]
        return EnrichmentSummary(
            domain_valid=self.email.domain_valid,
            is_free_email=self.email.is_free_email,
            website_live=self.website.website_live,
            website_status_code=self.website.status_code,
            website_title=self.website.title,
            enrichment_errors=[i.as_text() for i in issues],
            email_domain=self.email.domain,
        )


class EnrichmentCoordinator:
    def __init__(
        self,
        mx_resolver: MxResolver,
        http_client: SecureHttpClient,
        *,
        dns_concurrency: int = 10,
        http_concurrency: int = 5,
        website_budget_s: float = WEBSITE_BUDGET_S,
    ) -> None:
        self._mx = mx_resolver
        self._http = http_client
        self._dns_slots = asyncio.Semaphore(dns_concurrency)
        self._http_slots = asyncio.Semaphore(http_concurrency)
        self._website_budget_s = website_budget_s

    async def _email(self, email: str | None) -> EmailDomainResult:
        async with self._dns_slots:
            return await check_email_domain(email, self._mx)

    async def _website(self, domain: str | None) -> WebsiteResult:
        async with self._http_slots:
            return await check_website(domain, self._http, budget_s=self._website_budget_s)

    async def enrich(
        self,
        extraction: ExtractionV1,
        *,
        reuse_email: EmailDomainResult | None = None,
        reuse_website: WebsiteResult | None = None,
    ) -> EnrichmentOutcome:
        """``reuse_*`` lets recovery skip checks already persisted for the run (AD-24)."""
        email_task = (
            _done(reuse_email) if reuse_email is not None else self._email(extraction.email)
        )
        website_task = (
            _done(reuse_website)
            if reuse_website is not None
            else self._website(extraction.company_domain)
        )
        email_result, website_result = await asyncio.gather(
            email_task, website_task, return_exceptions=True
        )
        if isinstance(email_result, BaseException):
            logger.exception("email enrichment crashed", exc_info=email_result)
            email_result = EmailDomainResult(
                status="ERROR",
                issues=[EnrichmentIssue("email_domain", "CHECK_CRASHED", "internal error")],
            )
        if isinstance(website_result, BaseException):
            logger.exception("website enrichment crashed", exc_info=website_result)
            website_result = WebsiteResult(
                status="ERROR",
                issues=[EnrichmentIssue("website", "CHECK_CRASHED", "internal error")],
            )
        return EnrichmentOutcome(email=email_result, website=website_result)


async def _done(value):
    return value
