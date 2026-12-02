"""Validating a webhook destination when the operator saves it (AD-28, plan §7.6).

Rules: https only, no credentials, port 443, and every address the host resolves to must be
public. Saving is only the first check: every delivery re-resolves and re-validates the host
inside the Secure HTTP Client (the connection uses exactly the validated addresses), so a
host that later rebinds to a private address is refused at send time.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from aiohttp.abc import AbstractResolver

from app.security.http_client import (
    WEBHOOK_POLICY,
    HttpPolicy,
    SecureHttpError,
    ValidatingResolver,
    _BlockedAddress,
    validate_url,
)

MAX_URL_CHARS = 2048


class DestinationError(Exception):
    """code is WEBHOOK_URL_INVALID (malformed or unusable) or WEBHOOK_URL_UNSAFE (SSRF rule)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _invalid(message: str) -> DestinationError:
    return DestinationError("WEBHOOK_URL_INVALID", message)


def _unsafe(message: str) -> DestinationError:
    return DestinationError("WEBHOOK_URL_UNSAFE", message)


def check_static(url: str, policy: HttpPolicy = WEBHOOK_POLICY) -> str:
    """Syntax and policy checks that need no network. Returns the normalized URL."""
    if not isinstance(url, str):
        raise _invalid("url must be a string or null.")
    url = url.strip()
    if not url:
        raise _invalid("url must not be empty; send null to remove the destination.")
    if len(url) > MAX_URL_CHARS:
        raise _invalid(f"url must be at most {MAX_URL_CHARS} characters.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise _invalid("url must not contain whitespace or control characters.")
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError for an invalid port
    except ValueError as exc:
        raise _invalid("url is not a valid URL.") from exc
    if parts.scheme.lower() not in policy.allowed_schemes:
        raise _invalid("Only https:// webhook URLs are accepted.")
    if not parts.hostname:
        raise _invalid("url has no host.")
    if parts.fragment:
        raise _invalid("url must not contain a #fragment.")
    try:
        validate_url(url, policy)
    except SecureHttpError as exc:
        if exc.code == "BLOCKED_ADDRESS":
            raise _unsafe("The destination address is private, local or reserved.") from exc
        raise _unsafe(f"The destination is not allowed: {exc.message}.") from exc
    host = parts.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise _unsafe("Local host names are not allowed as webhook destinations.")
    return url


async def validate_destination(
    url: str,
    *,
    resolver: AbstractResolver | None = None,
    policy: HttpPolicy = WEBHOOK_POLICY,
) -> str:
    """Static checks plus DNS: every resolved address must be public."""
    url = check_static(url, policy)
    host = urlsplit(url).hostname or ""
    try:
        ipaddress.ip_address(host)
        return url  # an IP literal was fully validated by check_static
    except ValueError:
        pass
    validating = ValidatingResolver(policy, resolver)
    try:
        await validating.resolve(host, 443)
    except _BlockedAddress as exc:
        raise _unsafe(
            "The destination host resolves to a private, local or reserved address."
        ) from exc
    except OSError as exc:
        raise _invalid("The destination host could not be resolved.") from exc
    finally:
        if resolver is None:
            await validating.close()
    return url
