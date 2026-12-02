"""Email & Domain Intelligence (plan §12.1): syntax-derived domain, live MX lookup, free provider.

A valid MX means the domain can receive mail; it does not prove the mailbox or person exists.
"""

from __future__ import annotations

import time
from typing import Literal, Protocol

import dns.asyncresolver
import dns.exception
import dns.resolver

from app.domain.free_email import is_free_email_domain
from app.enrichment.types import EmailDomainResult, EnrichmentIssue

DNS_LIFETIME_S = 3.0  # total budget per lookup
DNS_TRY_TIMEOUT_S = 1.0  # per nameserver, so one stalled resolver cannot eat the whole budget


class MxLookupError(Exception):
    def __init__(self, kind: Literal["NXDOMAIN", "NO_ANSWER", "FAILED"], message: str):
        super().__init__(message)
        self.kind = kind


class MxResolver(Protocol):
    async def mx(self, domain: str) -> list[tuple[int, str]]: ...


class DnsPythonMxResolver:
    """Live DNS via dnspython's async resolver (system nameservers)."""

    def __init__(
        self,
        lifetime_s: float = DNS_LIFETIME_S,
        *,
        try_timeout_s: float = DNS_TRY_TIMEOUT_S,
        nameservers: list[str] | None = None,
    ) -> None:
        self._resolver = dns.asyncresolver.Resolver()
        if nameservers:
            self._resolver.nameservers = nameservers
        self._resolver.lifetime = lifetime_s
        self._resolver.timeout = try_timeout_s

    async def mx(self, domain: str) -> list[tuple[int, str]]:
        try:
            answer = await self._resolver.resolve(domain, "MX")
        except dns.resolver.NXDOMAIN as exc:
            raise MxLookupError("NXDOMAIN", "domain does not exist") from exc
        except dns.resolver.NoAnswer as exc:
            raise MxLookupError("NO_ANSWER", "domain has no MX records") from exc
        except dns.exception.Timeout as exc:
            raise MxLookupError("FAILED", "DNS lookup timed out") from exc
        except (dns.resolver.NoNameservers, dns.exception.DNSException) as exc:
            raise MxLookupError("FAILED", f"DNS lookup failed ({type(exc).__name__})") from exc
        return [(r.preference, r.exchange.to_text()) for r in answer]


async def check_email_domain(email: str | None, resolver: MxResolver) -> EmailDomainResult:
    if not email or "@" not in email:
        return EmailDomainResult(status="SKIPPED")
    started = time.perf_counter()
    domain = email.rsplit("@", 1)[1].lower().rstrip(".")
    is_free = is_free_email_domain(domain)

    def done(**kwargs) -> EmailDomainResult:
        return EmailDomainResult(
            domain=domain,
            is_free_email=is_free,
            duration_ms=int((time.perf_counter() - started) * 1000),
            **kwargs,
        )

    try:
        records = await resolver.mx(domain)
    except MxLookupError as exc:
        if exc.kind == "NXDOMAIN":
            issue = EnrichmentIssue("email_domain", "EMAIL_DOMAIN_NXDOMAIN", f"{domain}: {exc}")
            return done(status="NEGATIVE", domain_valid=False, issues=[issue])
        if exc.kind == "NO_ANSWER":
            issue = EnrichmentIssue("email_domain", "EMAIL_DOMAIN_NO_MX", f"{domain}: {exc}")
            return done(status="NEGATIVE", domain_valid=False, issues=[issue])
        # Unknown result (timeout/SERVFAIL): null, never a verified negative (C-10).
        issue = EnrichmentIssue("email_domain", "DNS_LOOKUP_FAILED", f"{domain}: {exc}")
        return done(status="ERROR", domain_valid=None, issues=[issue])

    hosts = [host.rstrip(".") for _, host in sorted(records) if host.rstrip(".")]
    if not hosts:  # RFC 7505 null MX ("."): the domain explicitly accepts no mail
        issue = EnrichmentIssue(
            "email_domain", "EMAIL_DOMAIN_NO_MX", f"{domain}: domain publishes a null MX record"
        )
        return done(status="NEGATIVE", domain_valid=False, issues=[issue])
    return done(status="OK", domain_valid=True, mx_hosts=hosts[:10])
