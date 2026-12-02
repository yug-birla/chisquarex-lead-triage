"""Secure HTTP Client (AD-28, blueprint §7.4, plan §13.4).

SSRF defences:
- only allowed schemes and ports; no credentials in URLs;
- IP-literal hosts are validated before connecting (aiohttp skips the resolver for literals);
- every hostname is resolved by ``ValidatingResolver``, the *only* resolution used for the
  connection, and the request is refused if ANY resolved address is non-public. Because the
  connector connects to exactly the validated addresses, a DNS-rebinding answer between a
  "check" and a "connect" is impossible (there is no separate check);
- redirects are followed manually and every hop is revalidated; sensitive headers are dropped
  on cross-origin hops;
- total/connect timeouts across all hops and a response-size cap; no proxies from the
  environment, no cookies.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver

from app.security.http_read import read_capped

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})


def is_public_address(ip: IpAddress) -> bool:
    """True only for globally routable unicast addresses (unwrapping IPv6 transition forms)."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public_address(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            return is_public_address(ip.sixtofour)
        if ip.teredo is not None:
            return is_public_address(ip.teredo[1])
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


@dataclass(frozen=True)
class HttpPolicy:
    name: str
    allowed_schemes: frozenset[str]
    allowed_ports: frozenset[int]
    max_redirects: int
    max_body_bytes: int
    # Test-only override; production code always uses is_public_address.
    address_allowed: Callable[[IpAddress], bool] = field(default=is_public_address)


ENRICHMENT_POLICY = HttpPolicy(
    name="enrichment",
    allowed_schemes=frozenset({"http", "https"}),
    allowed_ports=frozenset({80, 443}),
    max_redirects=5,
    max_body_bytes=256 * 1024,
)

WEBHOOK_POLICY = HttpPolicy(
    name="webhook",
    allowed_schemes=frozenset({"https"}),
    allowed_ports=frozenset({443}),
    max_redirects=0,
    max_body_bytes=16 * 1024,
)


class SecureHttpError(Exception):
    """Codes: UNSAFE_URL, BLOCKED_ADDRESS, TOO_MANY_REDIRECTS, TIMEOUT, DNS_FAILED,
    TLS_ERROR, CONNECTION_FAILED."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class _BlockedAddress(Exception):
    """Raised inside the resolver. Deliberately NOT an OSError, so aiohttp does not wrap it
    into a generic DNS error and the client can report BLOCKED_ADDRESS precisely."""

    def __init__(self, host: str, address: str):
        super().__init__(f"{host} resolves to a non-public address")
        self.host = host
        self.address = address


class ValidatingResolver(AbstractResolver):
    def __init__(self, policy: HttpPolicy, inner: AbstractResolver | None = None) -> None:
        self._policy = policy
        self._inner = inner or aiohttp.ThreadedResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[dict[str, Any]]:
        infos = await self._inner.resolve(host, port, family)
        if not infos:
            raise OSError(f"no addresses for {host}")
        for info in infos:
            address = ipaddress.ip_address(info["host"].split("%", 1)[0])
            if not self._policy.address_allowed(address):
                raise _BlockedAddress(host, str(address))
        return infos

    async def close(self) -> None:
        await self._inner.close()


@dataclass(frozen=True)
class SecureResponse:
    status: int
    url: str
    headers: dict[str, str]
    body: bytes
    truncated: bool
    redirects: list[str]


def validate_url(url: str, policy: HttpPolicy) -> None:
    """Static URL checks (scheme, credentials, port, IP literal). Raises SecureHttpError."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise SecureHttpError("UNSAFE_URL", "malformed URL") from exc
    scheme = parts.scheme.lower()
    if scheme not in policy.allowed_schemes:
        raise SecureHttpError("UNSAFE_URL", f"scheme '{scheme}' is not allowed")
    if parts.username is not None or parts.password is not None:
        raise SecureHttpError("UNSAFE_URL", "credentials in URL are not allowed")
    host = parts.hostname
    if not host:
        raise SecureHttpError("UNSAFE_URL", "URL has no host")
    effective_port = port or (443 if scheme == "https" else 80)
    if effective_port not in policy.allowed_ports:
        raise SecureHttpError("UNSAFE_URL", f"port {effective_port} is not allowed")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        return
    if not policy.address_allowed(literal):
        raise SecureHttpError("BLOCKED_ADDRESS", "destination address is not public")


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    return parts.scheme, (parts.hostname or "").lower(), parts.port


class SecureHttpClient:
    def __init__(
        self,
        policy: HttpPolicy,
        *,
        inner_resolver: AbstractResolver | None = None,
        user_agent: str = "LeadTriage/1.0",
        max_connections: int = 20,
    ) -> None:
        self.policy = policy
        self._inner_resolver = inner_resolver
        self._user_agent = user_agent
        self._max_connections = max_connections
        self._session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                resolver=ValidatingResolver(self.policy, self._inner_resolver),
                use_dns_cache=False,  # every connection goes through validation
                limit=self._max_connections,
            )
            self._session = aiohttp.ClientSession(
                connector=connector,
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                auto_decompress=True,
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        total_timeout_s: float,
        connect_timeout_s: float = 3.0,
    ) -> SecureResponse:
        try:
            async with asyncio.timeout(total_timeout_s):
                return await self._request(method, url, headers or {}, json_body, connect_timeout_s)
        except TimeoutError as exc:
            raise SecureHttpError("TIMEOUT", f"no response within {total_timeout_s:.1f}s") from exc

    async def _request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        json_body: Any,
        connect_timeout_s: float,
    ) -> SecureResponse:
        session = await self._get_session()
        current_url, current_method = url, method.upper()
        current_headers = {"User-Agent": self._user_agent, **headers}
        redirects: list[str] = []
        while True:
            validate_url(current_url, self.policy)
            try:
                async with session.request(
                    current_method,
                    current_url,
                    headers=current_headers,
                    json=json_body if current_method not in ("GET", "HEAD") else None,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(connect=connect_timeout_s),
                ) as response:
                    location = response.headers.get("Location")
                    if response.status in (301, 302, 303, 307, 308) and location:
                        if len(redirects) >= self.policy.max_redirects:
                            if self.policy.max_redirects == 0:
                                # Redirects not followed: report the 3xx to the caller.
                                return await self._read(response, current_url, redirects)
                            raise SecureHttpError("TOO_MANY_REDIRECTS", "redirect limit exceeded")
                        next_url = urljoin(current_url, location)
                        if _origin(next_url) != _origin(current_url):
                            current_headers = {
                                k: v
                                for k, v in current_headers.items()
                                if k.lower() not in SENSITIVE_HEADERS
                            }
                        if response.status == 303 or (
                            response.status in (301, 302) and current_method == "POST"
                        ):
                            current_method, json_body = "GET", None
                        redirects.append(next_url)
                        current_url = next_url
                        continue
                    return await self._read(response, current_url, redirects)
            except _BlockedAddress as exc:
                raise SecureHttpError("BLOCKED_ADDRESS", str(exc)) from exc
            except aiohttp.ClientConnectorDNSError as exc:
                raise SecureHttpError("DNS_FAILED", "host could not be resolved") from exc
            except (aiohttp.ClientConnectorCertificateError, aiohttp.ClientSSLError) as exc:
                raise SecureHttpError("TLS_ERROR", "TLS handshake or certificate failed") from exc
            except aiohttp.ClientConnectorError as exc:
                raise SecureHttpError("CONNECTION_FAILED", "connection failed") from exc
            except aiohttp.ClientError as exc:
                raise SecureHttpError("CONNECTION_FAILED", type(exc).__name__) from exc

    async def _read(
        self, response: aiohttp.ClientResponse, url: str, redirects: list[str]
    ) -> SecureResponse:
        body, truncated = await read_capped(response.content, self.policy.max_body_bytes)
        return SecureResponse(
            status=response.status,
            url=url,
            headers={k.lower(): v for k, v in response.headers.items()},
            body=body,
            truncated=truncated,
            redirects=redirects,
        )
