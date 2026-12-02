"""M12 unit tests: adapters, retry classification, Retry-After, redaction, destination rules."""

import json
import socket
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest
from aiohttp.abc import AbstractResolver

from app.api.webhooks import secret_matches
from app.security.http_client import SecureHttpError
from app.webhooks import adapters
from app.webhooks.adapters import detect_adapter, redact_destination, render
from app.webhooks.delivery import (
    RETRY_AFTER_CAP_S,
    classify_error,
    classify_response,
    delivery_headers,
    parse_retry_after,
    response_excerpt,
    retry_delay_s,
)
from app.webhooks.destination import DestinationError, check_static, validate_destination
from app.webhooks.payload import build_payload


def payload(**lead_overrides):
    extracted = {
        "contact_name": "Priya",
        "email": "priya@northstarrobotics.ai",
        "company_name": "Northstar Robotics",
        "company_domain": "northstarrobotics.ai",
        "intent": "SALES",
        "urgency": "MEDIUM",
        "budget": "~$15k",
        "summary": "Wants an AI support triage agent.",
        "confidence_score": 0.9,
        "missing_fields": [],
    }
    base = dict(
        delivery_id="d6b0c8a4-0000-4000-8000-000000000001",
        event_type="lead.qualified",
        occurred_at=datetime(2026, 12, 3, 10, 0, tzinfo=UTC),
        lead_id="1f0e0000-0000-4000-8000-000000000002",
        status="AUTO_QUALIFIED",
        source="email",
        external_id=None,
        raw_text="Hi, I'm Priya...",
        extracted=extracted,
        enrichment={
            "domain_valid": True,
            "is_free_email": False,
            "website_live": True,
            "website_status_code": 200,
            "website_title": "Northstar",
        },
        routing_reason="AUTO_QUALIFIED: intent=SALES, confidence 0.90.",
    )
    base.update(lead_overrides)
    return build_payload(**base)


# ---------------------------------------------------------------- adapter detection


@pytest.mark.parametrize(
    ("url", "adapter"),
    [
        ("https://discord.com/api/webhooks/123/abc", "discord"),
        ("https://discordapp.com/api/webhooks/123/abc", "discord"),
        ("https://canary.discord.com/api/webhooks/1/x", "discord"),
        ("https://discord.com/channels/1/2", "generic"),  # not a webhook path
        ("https://evil.com/api/webhooks/1/x", "generic"),
        ("https://discord.com.evil.com/api/webhooks/1/x", "generic"),
        ("https://hooks.slack.com/services/T0/B0/XYZ", "slack"),
        ("https://hooks.slack.com/workflows/T0/A0", "generic"),
        ("https://webhook.site/1234-abcd", "generic"),
        (None, "generic"),
    ],
)
def test_detect_adapter(url, adapter):
    assert detect_adapter(url) == adapter


def test_generic_sends_canonical_payload_unchanged():
    p = payload()
    assert render("generic", p) is p
    assert p["schema_version"] == "1.0" and p["event_id"] == p["event_id"]


def test_discord_shape():
    body = render("discord", payload())
    assert set(body) == {"content", "embeds", "allowed_mentions"}
    assert body["allowed_mentions"] == {"parse": []}
    assert "Northstar Robotics" in body["content"] and "AUTO_QUALIFIED" in body["content"]
    embed = body["embeds"][0]
    names = [f["name"] for f in embed["fields"]]
    assert {"Intent", "Urgency", "Email", "Domain", "Budget", "Confidence"} <= set(names)
    assert names[-1] == "Routing reason"
    assert embed["description"] == "Wants an AI support triage agent."
    json.dumps(body)  # serializable


def test_discord_limits_and_mention_escaping():
    huge = "x" * 9000
    p = payload(
        routing_reason="@everyone " + huge,
        extracted={
            "company_name": "@here " + huge,
            "summary": huge,
            "intent": "SALES",
            "email": "a@b.co",
            "budget": huge,
        },
    )
    body = render("discord", p)
    embed = body["embeds"][0]
    assert len(body["content"]) <= adapters.DISCORD_CONTENT_MAX
    assert len(embed["title"]) <= adapters.DISCORD_TITLE_MAX
    assert len(embed["description"]) <= adapters.DISCORD_DESCRIPTION_MAX
    assert len(embed["fields"]) <= adapters.DISCORD_FIELDS_MAX
    for field in embed["fields"]:
        assert len(field["name"]) <= adapters.DISCORD_FIELD_NAME_MAX
        assert len(field["value"]) <= adapters.DISCORD_FIELD_VALUE_MAX
    assert adapters._embed_size(embed) <= adapters.DISCORD_EMBED_TOTAL_MAX
    text = json.dumps(body)
    assert "@everyone" not in text and "@here" not in text
    assert embed["fields"][-1]["value"].endswith(adapters.ELLIPSIS) or len(embed["fields"]) < 10


def test_slack_shape_and_escaping():
    p = payload(
        extracted={
            "company_name": "<!channel> A&B <https://x|y>",
            "intent": "SALES",
            "summary": "<b>hi</b>",
        }
    )
    body = render("slack", p)
    assert set(body) == {"text", "blocks"}
    assert "AUTO_QUALIFIED" in body["text"]
    dumped = json.dumps(body)
    assert "<!channel>" not in dumped and "&lt;!channel&gt;" in dumped
    assert "A&amp;B" in dumped and "&lt;b&gt;hi&lt;/b&gt;" in dumped
    assert body["blocks"][0]["type"] == "section"
    assert body["blocks"][1]["fields"][0]["type"] == "mrkdwn"


def test_slack_limits():
    huge = "y" * 10000
    p = payload(
        routing_reason=huge,
        extracted={"summary": huge, "budget": huge, "company_name": huge, "intent": "SALES"},
    )
    body = render("slack", p)
    assert len(body["text"]) <= adapters.SLACK_TEXT_MAX
    assert len(body["blocks"][0]["text"]["text"]) <= adapters.SLACK_TEXT_MAX
    assert len(body["blocks"][1]["fields"]) <= adapters.SLACK_FIELDS_MAX
    for f in body["blocks"][1]["fields"]:
        assert len(f["text"]) <= adapters.SLACK_FIELD_MAX
    assert len(body["blocks"][2]["elements"][0]["text"]) <= adapters.SLACK_TEXT_MAX


def test_adapters_are_deterministic_for_retries():
    p = payload()
    assert render("discord", p) == render("discord", json.loads(json.dumps(p)))
    assert render("slack", p) == render("slack", json.loads(json.dumps(p)))


# ---------------------------------------------------------------- classification


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (200, "success"),
        (201, "success"),
        (202, "success"),
        (204, "success"),
        (301, "fatal"),
        (302, "fatal"),
        (307, "fatal"),
        (308, "fatal"),
        (400, "fatal"),
        (401, "fatal"),
        (403, "fatal"),
        (404, "fatal"),
        (410, "fatal"),
        (422, "fatal"),
        (408, "retry"),
        (425, "retry"),
        (429, "retry"),
        (500, "retry"),
        (502, "retry"),
        (503, "retry"),
        (504, "retry"),
    ],
)
def test_status_retryability_table(status, kind):
    assert classify_response(status, {}).kind == kind


@pytest.mark.parametrize(
    ("code", "kind", "error_code"),
    [
        ("TIMEOUT", "retry", "TIMEOUT"),
        ("CONNECTION_FAILED", "retry", "CONNECTION_FAILED"),
        ("DNS_FAILED", "retry", "DNS_FAILED"),
        ("TLS_ERROR", "retry", "TLS_ERROR"),
        ("BLOCKED_ADDRESS", "fatal", "UNSAFE_DESTINATION"),
        ("UNSAFE_URL", "fatal", "UNSAFE_DESTINATION"),
        ("TOO_MANY_REDIRECTS", "fatal", "UNSAFE_DESTINATION"),
    ],
)
def test_error_retryability_table(code, kind, error_code):
    verdict = classify_error(SecureHttpError(code, "x"))
    assert (verdict.kind, verdict.error_code) == (kind, error_code)


def test_retry_after_seconds_and_http_date():
    now = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    assert parse_retry_after("45") == 45
    assert parse_retry_after(format_datetime(now + timedelta(seconds=90), usegmt=True), now) == 90
    assert parse_retry_after(format_datetime(now - timedelta(seconds=5), usegmt=True), now) == 0
    assert parse_retry_after("soon") is None and parse_retry_after(None) is None
    assert classify_response(429, {"retry-after": "70"}).retry_after_s == 70


def test_retry_schedule_and_retry_after_limits():
    assert [retry_delay_s(n, None) for n in (1, 2, 3)] == [30, 120, 600]
    assert retry_delay_s(1, 5) == 30  # the schedule is a floor
    assert retry_delay_s(1, 300) == 300  # a longer Retry-After is honoured
    assert retry_delay_s(2, 99999) == RETRY_AFTER_CAP_S  # ...up to 15 minutes


def test_response_excerpt_is_capped_and_redacted():
    body = json.dumps({"api_token": "sk-123", "ok": True, "pad": "z" * 5000}).encode()
    excerpt = response_excerpt(body)
    assert len(excerpt) <= 2048 and "sk-123" not in excerpt and '"ok": true' in excerpt
    assert "abc" not in response_excerpt(b"see https://h.example/x?token=abc")


def test_headers_carry_stable_idempotency_key():
    headers = delivery_headers("d-1")
    assert headers == {
        "X-Event-Id": "d-1",
        "Idempotency-Key": "d-1",
        "X-Webhook-Schema-Version": "1.0",
    }


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://discord.com/api/webhooks/123/SECRETTOKENabcd", "https://discord.com/…abcd"),
        ("https://webhook.site/1234-5678?token=x", "https://webhook.site/…5678"),
        ("https://example.com", "https://example.com"),
        (None, None),
    ],
)
def test_redact_destination(url, expected):
    assert redact_destination(url) == expected


# ---------------------------------------------------------------- destination validation


class StaticResolver(AbstractResolver):
    def __init__(self, table):
        self.table = table

    async def resolve(self, host, port=0, family=socket.AF_INET):
        if host not in self.table:
            raise OSError(f"unknown host {host}")
        return [
            {
                "hostname": host,
                "host": ip,
                "port": port,
                "family": socket.AF_INET,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
            for ip in self.table[host]
        ]

    async def close(self):
        pass


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("http://webhook.site/x", "WEBHOOK_URL_INVALID"),
        ("ftp://webhook.site/x", "WEBHOOK_URL_INVALID"),
        ("not a url", "WEBHOOK_URL_INVALID"),
        ("https://", "WEBHOOK_URL_INVALID"),
        ("", "WEBHOOK_URL_INVALID"),
        ("https://webhook.site/x#frag", "WEBHOOK_URL_INVALID"),
        ("https://exa mple.com/", "WEBHOOK_URL_INVALID"),
        ("https://webhook.site/" + "a" * 2100, "WEBHOOK_URL_INVALID"),
        ("https://user:pw@webhook.site/x", "WEBHOOK_URL_UNSAFE"),
        ("https://webhook.site:8443/x", "WEBHOOK_URL_UNSAFE"),
        ("https://webhook.site:80/x", "WEBHOOK_URL_UNSAFE"),
        ("https://127.0.0.1/x", "WEBHOOK_URL_UNSAFE"),
        ("https://10.0.0.5/x", "WEBHOOK_URL_UNSAFE"),
        ("https://192.168.1.10/x", "WEBHOOK_URL_UNSAFE"),
        ("https://169.254.169.254/latest", "WEBHOOK_URL_UNSAFE"),
        ("https://[::1]/x", "WEBHOOK_URL_UNSAFE"),
        ("https://[::ffff:10.0.0.1]/x", "WEBHOOK_URL_UNSAFE"),
        ("https://0.0.0.0/x", "WEBHOOK_URL_UNSAFE"),
        ("https://localhost/x", "WEBHOOK_URL_UNSAFE"),
        ("https://api.localhost/x", "WEBHOOK_URL_UNSAFE"),
    ],
)
def test_static_destination_rules(url, code):
    with pytest.raises(DestinationError) as info:
        check_static(url)
    assert info.value.code == code


def test_static_rules_accept_https_443():
    assert check_static(" https://webhook.site/abc ") == "https://webhook.site/abc"
    assert check_static("https://hooks.slack.com:443/services/T/B/X")


async def test_destination_must_resolve_to_public_addresses_only():
    resolver = StaticResolver(
        {
            "public.example": ["93.184.215.14"],
            "private.example": ["10.1.2.3"],
            "mixed.example": ["93.184.215.14", "127.0.0.1"],  # one bad answer rejects all
            "metadata.example": ["169.254.169.254"],
        }
    )
    assert await validate_destination("https://public.example/h", resolver=resolver)
    for host in ("private.example", "mixed.example", "metadata.example"):
        with pytest.raises(DestinationError) as info:
            await validate_destination(f"https://{host}/h", resolver=resolver)
        assert info.value.code == "WEBHOOK_URL_UNSAFE"
    with pytest.raises(DestinationError) as info:
        await validate_destination("https://nxdomain.example/h", resolver=resolver)
    assert info.value.code == "WEBHOOK_URL_INVALID"


def test_secret_comparison():
    assert secret_matches("s" * 40, "s" * 40)
    assert not secret_matches("s" * 39, "s" * 40)
    assert not secret_matches("", "s" * 40)
