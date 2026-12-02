import pytest

from app.domain.extraction import ExtractionV1
from app.enrichment.coordinator import EnrichmentCoordinator
from app.enrichment.email_domain import MxLookupError, check_email_domain
from app.enrichment.website import check_website, extract_title
from app.security.http_client import SecureHttpError, SecureResponse


class FakeMx:
    def __init__(self, result):
        self.result = result
        self.queries = []

    async def mx(self, domain):
        self.queries.append(domain)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


# ---------------------------------------------------------------- email & domain


async def test_business_domain_with_mx_is_valid():
    result = await check_email_domain("rohan@AcmeLogistics.io", FakeMx([(10, "mx1.acme.io.")]))
    assert result.status == "OK"
    assert (result.domain, result.domain_valid, result.is_free_email) == (
        "acmelogistics.io", True, False,
    )  # fmt: skip
    assert result.mx_hosts == ["mx1.acme.io"]


async def test_free_provider_is_flagged_but_still_checked():
    result = await check_email_domain(
        "doc.rahul99@gmail.com", FakeMx([(5, "gmail-smtp-in.l.google.com.")])
    )
    assert result.is_free_email is True and result.domain_valid is True


@pytest.mark.parametrize(
    ("error", "status", "valid", "code"),
    [
        (MxLookupError("NXDOMAIN", "no such domain"), "NEGATIVE", False, "EMAIL_DOMAIN_NXDOMAIN"),
        (MxLookupError("NO_ANSWER", "no MX"), "NEGATIVE", False, "EMAIL_DOMAIN_NO_MX"),
        (MxLookupError("FAILED", "DNS lookup timed out"), "ERROR", None, "DNS_LOOKUP_FAILED"),
    ],
)  # fmt: skip
async def test_dns_failures_distinguish_negative_from_unknown(error, status, valid, code):
    result = await check_email_domain("a@dead.invalid", FakeMx(error))
    assert result.status == status
    assert result.domain_valid is valid
    assert result.issues[0].code == code
    assert result.issues[0].as_text().startswith(f"email_domain: {code} - ")


async def test_null_mx_means_no_mail():
    result = await check_email_domain("a@example.com", FakeMx([(0, ".")]))
    assert result.domain_valid is False
    assert result.issues[0].code == "EMAIL_DOMAIN_NO_MX"


async def test_missing_email_is_skipped_without_lookup():
    mx = FakeMx([(10, "mx")])
    result = await check_email_domain(None, mx)
    assert (
        result.status == "SKIPPED" and result.domain_valid is None and result.is_free_email is None
    )
    assert mx.queries == []


# ---------------------------------------------------------------- website


class ScriptedClient:
    def __init__(self, script):
        self.script = dict(script)
        self.urls = []

    async def request(self, method, url, *, total_timeout_s, **_):
        self.urls.append(url)
        step = self.script[url]
        if isinstance(step, Exception):
            raise step
        return step


def page(url, status=200, body=b"<html><title> Acme &amp; Co </title></html>", ctype="text/html"):
    return SecureResponse(status, url, {"content-type": ctype}, body, False, [])


async def test_live_site_with_title():
    client = ScriptedClient({"https://acme.io/": page("https://acme.io/")})
    result = await check_website("acme.io", client)
    assert (result.status, result.website_live, result.status_code, result.title) == (
        "OK", True, 200, "Acme & Co",
    )  # fmt: skip


async def test_http_error_status_is_not_live_but_recorded():
    client = ScriptedClient({"https://acme.io/": page("https://acme.io/", 404)})
    result = await check_website("acme.io", client)
    assert result.website_live is False and result.status_code == 404
    assert result.issues[0].code == "WEBSITE_HTTP_404"


async def test_dns_failure_tries_www_then_succeeds():
    client = ScriptedClient({
        "https://acme.io/": SecureHttpError("DNS_FAILED", "nx"),
        "https://www.acme.io/": page("https://www.acme.io/"),
    })  # fmt: skip
    result = await check_website("acme.io", client)
    assert result.website_live is True
    assert client.urls == ["https://acme.io/", "https://www.acme.io/"]


async def test_tls_failure_falls_back_to_http():
    client = ScriptedClient({
        "https://acme.io/": SecureHttpError("TLS_ERROR", "bad cert"),
        "http://acme.io/": page("http://acme.io/"),
    })  # fmt: skip
    result = await check_website("acme.io", client)
    assert result.website_live is True and result.final_url == "http://acme.io/"


async def test_timeout_is_not_live_with_error():
    client = ScriptedClient({"https://acme.io/": SecureHttpError("TIMEOUT", "no response")})
    result = await check_website("acme.io", client)
    assert result.website_live is False and result.status_code is None
    assert result.issues[0].code == "WEBSITE_TIMEOUT"


async def test_blocked_destination_is_reported_and_not_retried():
    client = ScriptedClient({"https://evil.io/": SecureHttpError("BLOCKED_ADDRESS", "internal")})
    result = await check_website("evil.io", client)
    assert result.status == "BLOCKED" and result.website_live is False
    assert result.issues[0].code == "WEBSITE_BLOCKED_UNSAFE_ADDRESS"
    assert client.urls == ["https://evil.io/"]


async def test_no_domain_is_skipped_without_request():
    client = ScriptedClient({})
    result = await check_website(None, client)
    assert result.status == "SKIPPED" and result.website_live is None and client.urls == []


@pytest.mark.parametrize(
    ("body", "ctype", "title"),
    [
        (b"<TITLE>Upper</TITLE>", "text/html", "Upper"),
        (b"<title>\n  multi\n line \n</title>", "text/html; charset=utf-8", "multi line"),
        ("<title>Café</title>".encode("latin-1"), "text/html; charset=iso-8859-1", "Café"),
        (b'<meta charset="windows-1252"><title>\x93Quoted\x94</title>', "text/html", "“Quoted”"),
        (b"<html>no title</html>", "text/html", None),
        (b"<title>json?</title>", "application/json", None),
        (b"<title>" + b"a" * 500 + b"</title>", "text/html", "a" * 200),
        (b"<title><script>alert(1)</script></title>", "text/html", "<script>alert(1)</script>"),
    ],
)
def test_title_extraction(body, ctype, title):
    assert extract_title(body, ctype) == title


# ---------------------------------------------------------------- coordinator


def extraction(**overrides):
    base = {
        "contact_name": "Rohan", "email": "rohan@acme.io", "company_name": "Acme",
        "company_domain": "acme.io", "intent": "SALES", "urgency": "HIGH", "budget": None,
        "summary": "s", "confidence_score": 0.9, "missing_fields": ["budget"],
    } | overrides  # fmt: skip
    return ExtractionV1(**base)


class ExplodingMx:
    async def mx(self, domain):
        raise RuntimeError("bug")


async def test_one_check_crashing_does_not_hide_the_other():
    client = ScriptedClient({"https://acme.io/": page("https://acme.io/")})
    outcome = await EnrichmentCoordinator(ExplodingMx(), client).enrich(extraction())
    summary = outcome.summary
    assert summary.website_live is True
    assert summary.domain_valid is None
    assert any("CHECK_CRASHED" in e for e in summary.enrichment_errors)


async def test_summary_matches_ps_shape_and_collects_errors():
    client = ScriptedClient({"https://acme.io/": SecureHttpError("TIMEOUT", "slow")})
    outcome = await EnrichmentCoordinator(FakeMx([(10, "mx.acme.io.")]), client).enrich(
        extraction()
    )
    data = outcome.summary.model_dump()
    assert set(data) == {
        "domain_valid", "is_free_email", "website_live", "website_status_code",
        "website_title", "enrichment_errors",
    }  # fmt: skip
    assert data["domain_valid"] is True and data["website_live"] is False
    assert data["enrichment_errors"][0].startswith("website: WEBSITE_TIMEOUT")


async def test_reuse_skips_completed_checks():
    first = await EnrichmentCoordinator(
        FakeMx([(10, "mx.acme.io.")]),
        ScriptedClient({"https://acme.io/": page("https://acme.io/")}),
    ).enrich(extraction())
    mx = FakeMx([(10, "mx")])
    client = ScriptedClient({})
    again = await EnrichmentCoordinator(mx, client).enrich(
        extraction(), reuse_email=first.email, reuse_website=first.website
    )
    assert mx.queries == [] and client.urls == []
    assert again.summary == first.summary


async def test_timeout_message_reports_overall_budget():
    client = ScriptedClient({
        "https://acme.io/": SecureHttpError("TLS_ERROR", "bad"),
        "http://acme.io/": SecureHttpError("TIMEOUT", "no response within 1.7s"),
    })  # fmt: skip
    result = await check_website("acme.io", client, budget_s=5.0)
    assert result.issues[0].code == "WEBSITE_TIMEOUT"
    assert "5.0s budget" in result.issues[0].message
