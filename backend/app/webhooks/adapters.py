"""Destination adapters (plan §10.3, B-6).

Discord and Slack reject arbitrary JSON, so a lead event is rendered into their message formats.
Every other HTTPS destination receives the canonical payload unchanged. Adapters are pure
functions of the stored snapshot, so a retry renders exactly the same body.

Limits enforced (Discord and Slack reject oversized messages with a 400, which is not retryable):

- Discord: content 2000, embed title 256, description 4096, field name 256, field value 1024,
  25 fields, 6000 characters across one embed. ``allowed_mentions`` disables @everyone, @here,
  role and user pings that lead text could otherwise trigger.
- Slack: text 3000 (we cap at 3000), section text 3000, each section field 2000, 10 fields per
  section. ``&``, ``<`` and ``>`` are escaped as Slack requires, so lead text cannot inject
  mentions (``<!channel>``) or links.
"""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlsplit

Adapter = Literal["generic", "discord", "slack"]

DISCORD_HOSTS = frozenset(
    {"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"}
)
SLACK_HOSTS = frozenset({"hooks.slack.com"})

DISCORD_CONTENT_MAX = 2000
DISCORD_TITLE_MAX = 256
DISCORD_DESCRIPTION_MAX = 4096
DISCORD_FIELD_NAME_MAX = 256
DISCORD_FIELD_VALUE_MAX = 1024
DISCORD_FIELDS_MAX = 25
DISCORD_EMBED_TOTAL_MAX = 6000
SLACK_TEXT_MAX = 3000
SLACK_FIELD_MAX = 2000
SLACK_FIELDS_MAX = 10

LIME = 0xC6FF3D  # the dashboard's accent colour
ELLIPSIS = "…"


def detect_adapter(url: str | None) -> Adapter:
    if not url:
        return "generic"
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or ""
    if host in DISCORD_HOSTS and path.startswith("/api/webhooks/"):
        return "discord"
    if host in SLACK_HOSTS and path.startswith("/services/"):
        return "slack"
    return "generic"


def redact_destination(url: str | None) -> str | None:
    """``scheme://host/…last4`` with no query string (plan §5.9). Webhook URLs carry their
    secret in the path (Discord tokens, Slack keys, webhook.site IDs)."""
    if not url:
        return None
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    port = f":{parts.port}" if parts.port and parts.port != 443 else ""
    path = parts.path.rstrip("/")
    tail = f"/…{path[-4:]}" if len(path) > 4 else (path or "")
    return f"{parts.scheme}://{host}{port}{tail}"


def truncate(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(ELLIPSIS))] + ELLIPSIS


def _lead_title(lead: dict[str, Any]) -> str:
    extracted = lead.get("extracted") or {}
    return (
        extracted.get("company_name")
        or extracted.get("contact_name")
        or extracted.get("email")
        or "Unnamed lead"
    )


def _confidence(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return str(value)


def _summary_fields(lead: dict[str, Any]) -> list[tuple[str, str]]:
    """(label, value) pairs shown by both chat adapters; empty values are skipped."""
    extracted = lead.get("extracted") or {}
    enrichment = lead.get("enrichment") or {}
    pairs = [
        ("Intent", extracted.get("intent")),
        ("Urgency", extracted.get("urgency")),
        ("Contact", extracted.get("contact_name")),
        ("Email", extracted.get("email")),
        ("Company", extracted.get("company_name")),
        ("Domain", extracted.get("company_domain")),
        ("Budget", extracted.get("budget")),
        ("Confidence", _confidence(extracted.get("confidence_score"))),
        (
            "Website",
            None
            if enrichment.get("website_live") is None
            else ("live" if enrichment.get("website_live") else "not live"),
        ),
        ("Source", lead.get("source")),
    ]
    return [(label, str(value)) for label, value in pairs if value not in (None, "")]


# ------------------------------------------------------------------------------------ Discord


def _discord_escape(text: str) -> str:
    """Neutralize mass mentions even if allowed_mentions were ignored by a proxy."""
    return text.replace("@everyone", "@​everyone").replace("@here", "@​here")


def render_discord(payload: dict[str, Any]) -> dict[str, Any]:
    lead = payload.get("lead") or {}
    extracted = lead.get("extracted") or {}
    title = _lead_title(lead)
    content = truncate(
        _discord_escape(
            f"{payload.get('event_type')}: {title} — {lead.get('status')} ({lead.get('lead_id')})"
        ),
        DISCORD_CONTENT_MAX,
    )
    fields = [
        {
            "name": truncate(label, DISCORD_FIELD_NAME_MAX),
            "value": truncate(_discord_escape(value), DISCORD_FIELD_VALUE_MAX),
            "inline": True,
        }
        for label, value in _summary_fields(lead)
    ]
    if lead.get("routing_reason"):
        fields.append(
            {
                "name": "Routing reason",
                "value": truncate(_discord_escape(lead["routing_reason"]), DISCORD_FIELD_VALUE_MAX),
                "inline": False,
            }
        )
    fields = fields[:DISCORD_FIELDS_MAX]
    embed: dict[str, Any] = {
        "title": truncate(_discord_escape(f"{lead.get('status')}: {title}"), DISCORD_TITLE_MAX),
        "description": truncate(
            _discord_escape(extracted.get("summary") or ""), DISCORD_DESCRIPTION_MAX
        ),
        "color": LIME,
        "fields": fields,
        "footer": {
            "text": truncate(
                f"event {payload.get('event_id')} · schema {payload.get('schema_version')}", 2048
            )
        },
    }
    if payload.get("occurred_at"):
        embed["timestamp"] = payload["occurred_at"]
    _fit_discord_embed(embed)
    return {"content": content, "embeds": [embed], "allowed_mentions": {"parse": []}}


def _embed_size(embed: dict[str, Any]) -> int:
    return (
        len(embed.get("title", ""))
        + len(embed.get("description", ""))
        + len(embed.get("footer", {}).get("text", ""))
        + sum(len(f["name"]) + len(f["value"]) for f in embed.get("fields", []))
    )


def _fit_discord_embed(embed: dict[str, Any]) -> None:
    """Keep the embed under Discord's 6000-character total: shorten the description first,
    then drop trailing fields."""
    overflow = _embed_size(embed) - DISCORD_EMBED_TOTAL_MAX
    if overflow > 0 and embed.get("description"):
        keep = max(0, len(embed["description"]) - overflow)
        embed["description"] = truncate(embed["description"], keep) if keep else ""
    while _embed_size(embed) > DISCORD_EMBED_TOTAL_MAX and embed["fields"]:
        embed["fields"].pop()


# -------------------------------------------------------------------------------------- Slack


def slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_slack(payload: dict[str, Any]) -> dict[str, Any]:
    lead = payload.get("lead") or {}
    extracted = lead.get("extracted") or {}
    title = slack_escape(_lead_title(lead))
    text = truncate(
        f"{payload.get('event_type')}: {title} — {lead.get('status')} ({lead.get('lead_id')})",
        SLACK_TEXT_MAX,
    )
    fields = [
        {"type": "mrkdwn", "text": truncate(f"*{label}*\n{slack_escape(value)}", SLACK_FIELD_MAX)}
        for label, value in _summary_fields(lead)
    ][:SLACK_FIELDS_MAX]
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": truncate(
                    f"*{lead.get('status')}: {title}*\n"
                    f"{slack_escape(extracted.get('summary') or '')}",
                    SLACK_TEXT_MAX,
                ),
            },
        }
    ]
    if fields:
        blocks.append({"type": "section", "fields": fields})
    if lead.get("routing_reason"):
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": truncate(
                            f"Routing: {slack_escape(lead['routing_reason'])}", SLACK_TEXT_MAX
                        ),
                    }
                ],
            }
        )
    return {"text": text, "blocks": blocks}


def render(adapter: Adapter, payload: dict[str, Any]) -> dict[str, Any]:
    if adapter == "discord":
        return render_discord(payload)
    if adapter == "slack":
        return render_slack(payload)
    return payload
