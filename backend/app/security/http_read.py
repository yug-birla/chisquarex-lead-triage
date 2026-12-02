"""Bounded body reading shared by all outbound HTTP clients."""

from __future__ import annotations

import aiohttp


async def read_capped(stream: aiohttp.StreamReader, limit: int) -> tuple[bytes, bool]:
    """Read until EOF or ``limit`` bytes; return (body, truncated).

    ``StreamReader.read(n)`` returns as soon as *any* data is buffered, so a single call can
    return a partial body for chunked or multi-packet responses. Loop until EOF instead.
    """
    chunks: list[bytes] = []
    total = 0
    while total <= limit:
        chunk = await stream.read(limit + 1 - total)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    body = b"".join(chunks)
    return body[:limit], len(body) > limit
