import pytest

from app.domain.domains import domain_display_forms, normalize_domain
from app.domain.free_email import is_free_email_domain


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("acme.io", "acme.io"),
        ("ACME.IO", "acme.io"),
        ("https://www.acme.io/path?q=1#frag", "acme.io"),
        ("http://acme.io:8080", "acme.io"),
        ("acme.io.", "acme.io"),
        ("user:pw@acme.io", "acme.io"),
        ("sub.acme.co.uk", "sub.acme.co.uk"),
        ("bücher.de", "xn--bcher-kva.de"),
        ("freightpulse.com", "freightpulse.com"),
    ],
)
def test_normalize_valid_domains(value, expected):
    assert normalize_domain(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "localhost",
        "127.0.0.1",
        "[::1]",
        "::1",
        "http://169.254.169.254/latest",
        "acme",
        "acme.123",
        "-acme.io",
        "acme-.io",
        "a..b.io",
        "acme.i",
        "x" * 64 + ".io",
    ],
)
def test_normalize_rejects_unusable_hosts(value):
    assert normalize_domain(value) is None


def test_display_forms_include_unicode_spelling():
    assert domain_display_forms("xn--bcher-kva.de") == {"xn--bcher-kva.de", "bücher.de"}


@pytest.mark.parametrize("domain", ["gmail.com", "Yahoo.com", "outlook.com", "hotmail.com."])
def test_ps_free_email_examples_are_free(domain):
    assert is_free_email_domain(domain)


@pytest.mark.parametrize("domain", ["acmelogistics.io", "northstar.ai", "gmail.co"])
def test_business_domains_are_not_free(domain):
    assert not is_free_email_domain(domain)
