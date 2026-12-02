"""Website Intelligence (plan §12.2): live HTTP check of the inferred company domain only.

Never fetches URLs from the raw lead text. One overall budget (default 5 s, the PS example)
covers all fallbacks: https -> (DNS failure) https://www. -> (TLS/connect failure) http.
"""

from __future__ import annotations

import html
import re
import time

from app.enrichment.types import EnrichmentIssue, WebsiteResult
from app.security.http_client import SecureHttpClient, SecureHttpError, SecureResponse

WEBSITE_BUDGET_S = 5.0
TITLE_MAX_CHARS = 200
MIN_ATTEMPT_S = 0.5

_TITLE = re.compile(rb"<title[^>]*>(.*?)</title\s*>", re.IGNORECASE | re.DOTALL)
_META_CHARSET = re.compile(rb"<meta[^>]+charset=[\"']?([A-Za-z0-9_\-]+)", re.IGNORECASE)
_HEADER_CHARSET = re.compile(r"charset=([A-Za-z0-9_\-]+)", re.IGNORECASE)


def extract_title(body: bytes, content_type: str | None) -> str | None:
    if content_type and "html" not in content_type.lower():
        return None
    match = _TITLE.search(body)
    if not match:
        return None
    charset = None
    if content_type and (m := _HEADER_CHARSET.search(content_type)):
        charset = m.group(1)
    elif m := _META_CHARSET.search(body[:4096]):
        charset = m.group(1).decode("ascii", "ignore")
    try:
        text = match.group(1).decode(charset or "utf-8", errors="replace")
    except LookupError:
        text = match.group(1).decode("utf-8", errors="replace")
    text = " ".join(html.unescape(text).split())
    return text[:TITLE_MAX_CHARS] or None


async def check_website(
    domain: str | None, client: SecureHttpClient, *, budget_s: float = WEBSITE_BUDGET_S
) -> WebsiteResult:
    if not domain:
        return WebsiteResult(status="SKIPPED")
    started = time.perf_counter()
    deadline = started + budget_s

    def elapsed_ms() -> int:
        return int((time.perf_counter() - started) * 1000)

    candidates = [f"https://{domain}/"]
    last_error: SecureHttpError | None = None
    tried: set[str] = set()
    while candidates:
        url = candidates.pop(0)
        if url in tried:
            continue
        tried.add(url)
        remaining = deadline - time.perf_counter()
        if remaining < MIN_ATTEMPT_S:
            break
        try:
            response = await client.request("GET", url, total_timeout_s=remaining)
        except SecureHttpError as exc:
            last_error = exc
            if exc.code == "BLOCKED_ADDRESS" or exc.code == "UNSAFE_URL":
                break
            if exc.code == "DNS_FAILED" and not domain.startswith("www."):
                candidates.append(f"https://www.{domain}/")
            elif exc.code in ("TLS_ERROR", "CONNECTION_FAILED") and url.startswith("https://"):
                candidates.append(url.replace("https://", "http://", 1))
            continue
        return _from_response(domain, response, elapsed_ms())

    return _from_error(domain, last_error, elapsed_ms(), budget_s)


def _from_response(domain: str, response: SecureResponse, duration_ms: int) -> WebsiteResult:
    live = 200 <= response.status <= 399
    title = extract_title(response.body, response.headers.get("content-type"))
    issues = []
    if not live:
        issues.append(
            EnrichmentIssue(
                "website",
                f"WEBSITE_HTTP_{response.status}",
                f"{response.url} returned HTTP {response.status}",
            )
        )
    return WebsiteResult(
        status="OK" if live else "NEGATIVE",
        domain=domain,
        website_live=live,
        status_code=response.status,
        title=title,
        final_url=response.url,
        issues=issues,
        duration_ms=duration_ms,
    )


_ERROR_CODES = {
    "TIMEOUT": "WEBSITE_TIMEOUT",
    "DNS_FAILED": "WEBSITE_DNS_FAILED",
    "TLS_ERROR": "WEBSITE_TLS_ERROR",
    "CONNECTION_FAILED": "WEBSITE_CONNECTION_FAILED",
    "TOO_MANY_REDIRECTS": "WEBSITE_TOO_MANY_REDIRECTS",
    "BLOCKED_ADDRESS": "WEBSITE_BLOCKED_UNSAFE_ADDRESS",
    "UNSAFE_URL": "WEBSITE_BLOCKED_UNSAFE_ADDRESS",
}


def _from_error(
    domain: str, error: SecureHttpError | None, duration_ms: int, budget_s: float
) -> WebsiteResult:
    if error is None or error.code == "TIMEOUT":
        # Report the overall PS-style budget, not the remaining time of the last fallback try.
        code, message = "WEBSITE_TIMEOUT", f"no response within the {budget_s:.1f}s budget"
    else:
        code, message = _ERROR_CODES.get(error.code, "WEBSITE_CONNECTION_FAILED"), error.message
    blocked = code == "WEBSITE_BLOCKED_UNSAFE_ADDRESS"
    return WebsiteResult(
        status="BLOCKED" if blocked else "NEGATIVE",
        domain=domain,
        website_live=False,  # attempted; "live" means answered within the strict timeout (C-10)
        issues=[EnrichmentIssue("website", code, f"{domain}: {message}")],
        duration_ms=duration_ms,
    )
