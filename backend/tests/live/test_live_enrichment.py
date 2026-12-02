"""Live DNS/HTTP checks against stable public targets (excluded from CI; run with -m live)."""

import uuid

import pytest

from app.enrichment.email_domain import DnsPythonMxResolver, check_email_domain
from app.enrichment.website import check_website
from app.security.http_client import ENRICHMENT_POLICY, SecureHttpClient, SecureHttpError

pytestmark = pytest.mark.live


async def test_live_mx_for_real_mail_domain():
    result = await check_email_domain("someone@google.com", DnsPythonMxResolver())
    assert result.domain_valid is True and result.mx_hosts


async def test_live_null_mx_domain():
    # example.com publishes an RFC 7505 null MX.
    result = await check_email_domain("someone@example.com", DnsPythonMxResolver())
    assert result.domain_valid is False


async def test_live_nonexistent_domain():
    result = await check_email_domain(f"a@nx-{uuid.uuid4().hex}.invalid", DnsPythonMxResolver())
    assert result.domain_valid is False
    assert result.issues[0].code == "EMAIL_DOMAIN_NXDOMAIN"


async def test_live_website_title():
    client = SecureHttpClient(ENRICHMENT_POLICY)
    try:
        result = await check_website("example.com", client)
    finally:
        await client.close()
    assert result.website_live is True
    assert result.status_code == 200
    assert result.title == "Example Domain"


async def test_live_public_name_resolving_to_loopback_is_blocked():
    """localtest.me is public DNS that resolves to 127.0.0.1: a real SSRF vector."""
    client = SecureHttpClient(ENRICHMENT_POLICY)
    try:
        with pytest.raises(SecureHttpError) as info:
            await client.request("GET", "http://localtest.me/", total_timeout_s=5)
    finally:
        await client.close()
    assert info.value.code in ("BLOCKED_ADDRESS", "DNS_FAILED")


async def test_live_dead_domain_website_degrades():
    client = SecureHttpClient(ENRICHMENT_POLICY)
    try:
        result = await check_website(f"nx-{uuid.uuid4().hex}.invalid", client)
    finally:
        await client.close()
    assert result.website_live is False
    assert result.issues
