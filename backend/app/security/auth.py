"""Supabase Auth access-token verification.

Tokens are verified cryptographically against the project's published JWKS (asymmetric keys:
the project signs with ES256). Signature, ``iss``, ``aud``, ``exp``, ``iat`` and ``sub`` are
all required. Symmetric algorithms (HS*) and ``none`` are never accepted, so a leaked
publishable/anon key cannot mint tokens. The verified ``sub`` is the only user identity the
API ever trusts.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import jwt
from jwt import PyJWK, PyJWKSet

ALLOWED_ALGORITHMS = ("ES256", "RS256")
LEEWAY_S = 30


class AuthError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class VerifiedUser:
    user_id: UUID
    email: str | None


KeyResolver = Callable[[str | None], Awaitable[Any]]


class TokenVerifier:
    def __init__(self, *, issuer: str, audience: str, key_resolver: KeyResolver) -> None:
        self.issuer = issuer
        self.audience = audience
        self._resolve = key_resolver

    async def verify(self, token: str) -> VerifiedUser:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AuthError("AUTH_INVALID", "Invalid access token.") from exc
        if header.get("alg") not in ALLOWED_ALGORITHMS:
            raise AuthError("AUTH_INVALID", "Invalid access token.")
        key = await self._resolve(header.get("kid"))
        if key is None:
            raise AuthError("AUTH_INVALID", "Invalid access token.")
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=list(ALLOWED_ALGORITHMS),
                audience=self.audience,
                issuer=self.issuer,
                leeway=LEEWAY_S,
                options={"require": ["exp", "iat", "sub", "aud", "iss"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthError("AUTH_EXPIRED", "Session expired; sign in again.") from exc
        except jwt.PyJWTError as exc:
            raise AuthError("AUTH_INVALID", "Invalid access token.") from exc
        try:
            user_id = UUID(str(claims["sub"]))
        except ValueError as exc:
            raise AuthError("AUTH_INVALID", "Invalid access token.") from exc
        if claims.get("role") not in (None, "authenticated"):
            raise AuthError("AUTH_INVALID", "Invalid access token.")
        email = claims.get("email")
        return VerifiedUser(user_id, email if isinstance(email, str) else None)


class JwksCache:
    """Fetches and caches the JWKS; refreshes on unknown ``kid`` (key rotation), rate-limited."""

    def __init__(
        self,
        url: str,
        *,
        ttl_s: float = 600.0,
        min_refresh_s: float = 30.0,
        fetch: Callable[[str], Awaitable[dict]] | None = None,
    ) -> None:
        self.url = url
        self.ttl_s = ttl_s
        self.min_refresh_s = min_refresh_s
        self._fetch = fetch or _fetch_json
        self._keys: dict[str | None, PyJWK] = {}
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()

    async def _refresh(self) -> None:
        data = await self._fetch(self.url)
        keyset = PyJWKSet.from_dict(data)
        self._keys = {k.key_id: k for k in keyset.keys}
        self._fetched_at = time.monotonic()

    async def resolve(self, kid: str | None):
        now = time.monotonic()
        stale = now - self._fetched_at > self.ttl_s
        if stale or (kid not in self._keys and now - self._fetched_at > self.min_refresh_s):
            async with self._lock:
                if time.monotonic() - self._fetched_at > min(self.min_refresh_s, self.ttl_s):
                    try:
                        await self._refresh()
                    except Exception as exc:  # keep serving cached keys if the fetch fails
                        if not self._keys:
                            raise AuthError(
                                "AUTH_UNAVAILABLE", "Authentication is temporarily unavailable."
                            ) from exc
        jwk = self._keys.get(kid)
        return jwk.key if jwk is not None else None


async def _fetch_json(url: str) -> dict:
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=5)
    async with aiohttp.ClientSession(timeout=timeout) as session, session.get(url) as resp:
        resp.raise_for_status()
        return await resp.json()


def supabase_verifier(supabase_url: str, audience: str = "authenticated") -> TokenVerifier:
    issuer = supabase_url.rstrip("/") + "/auth/v1"
    cache = JwksCache(issuer + "/.well-known/jwks.json")
    return TokenVerifier(issuer=issuer, audience=audience, key_resolver=cache.resolve)
