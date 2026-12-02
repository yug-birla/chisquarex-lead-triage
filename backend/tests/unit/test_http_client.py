import asyncio
import ipaddress
import json
import socket
from dataclasses import replace

import pytest
from aiohttp import web
from aiohttp.abc import AbstractResolver
from aiohttp.test_utils import TestServer

from app.security.http_client import (
    ENRICHMENT_POLICY,
    WEBHOOK_POLICY,
    SecureHttpClient,
    SecureHttpError,
    is_public_address,
    validate_url,
)

# ---------------------------------------------------------------- address classification


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
        "0.0.0.0", "224.0.0.1", "240.0.0.1", "255.255.255.255", "::1", "::", "fc00::1",
        "fe80::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "2002:7f00:1::1",
        "192.0.2.1", "198.51.100.7",
    ],
)  # fmt: skip
def test_non_public_addresses_are_rejected(address):
    assert not is_public_address(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", ["93.184.215.14", "8.8.8.8", "2606:4700:4700::1111"])
def test_public_addresses_are_allowed(address):
    assert is_public_address(ipaddress.ip_address(address))


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("ftp://example.com/", "UNSAFE_URL"),
        ("file:///etc/passwd", "UNSAFE_URL"),
        ("gopher://example.com/", "UNSAFE_URL"),
        ("http://user:pw@example.com/", "UNSAFE_URL"),
        ("http://example.com:8080/", "UNSAFE_URL"),
        ("http://example.com:22/", "UNSAFE_URL"),
        ("http://127.0.0.1/", "BLOCKED_ADDRESS"),
        ("http://169.254.169.254/latest/meta-data/", "BLOCKED_ADDRESS"),
        ("http://[::1]/", "BLOCKED_ADDRESS"),
        ("http://[::ffff:127.0.0.1]/", "BLOCKED_ADDRESS"),
        ("http://example.com:99999/", "UNSAFE_URL"),
    ],
)
def test_static_url_validation(url, code):
    with pytest.raises(SecureHttpError) as info:
        validate_url(url, ENRICHMENT_POLICY)
    assert info.value.code == code


def test_webhook_policy_requires_https_on_443():
    validate_url("https://webhook.site/abc", WEBHOOK_POLICY)
    for url in ("http://webhook.site/abc", "https://webhook.site:8443/abc"):
        with pytest.raises(SecureHttpError):
            validate_url(url, WEBHOOK_POLICY)


# ---------------------------------------------------------------- live local servers

LOOPBACK = ipaddress.ip_address("127.0.0.1")


class StaticResolver(AbstractResolver):
    """Maps test hostnames to fixed addresses (simulates attacker-controlled DNS)."""

    def __init__(self, table):
        self.table = table

    async def resolve(self, host, port=0, family=socket.AF_INET):
        if host not in self.table:
            raise OSError(f"unknown host {host}")
        return [
            {"hostname": host, "host": ip, "port": port, "family": socket.AF_INET, "proto": 0,
             "flags": socket.AI_NUMERICHOST}
            for ip in self.table[host]
        ]  # fmt: skip

    async def close(self):
        pass


def text_handler(text):
    async def handler(_):
        return web.Response(text=text)

    return handler


def body_handler(body):
    async def handler(_):
        return web.Response(body=body)

    return handler


def loopback_only(ip):
    return ip == LOOPBACK  # 127.0.0.2+ stand in for "internal" addresses


@pytest.fixture
async def servers():
    started = []

    async def start(routes):
        app = web.Application()
        for path, handler in routes.items():
            app.router.add_route("*", path, handler)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        started.append(server)
        return server

    yield start
    for server in started:
        await server.close()


def make_client(
    ports, *, table=None, max_redirects=5, max_body=256 * 1024, predicate=loopback_only
):
    policy = replace(
        ENRICHMENT_POLICY,
        allowed_ports=frozenset(ports),
        address_allowed=predicate,
        max_redirects=max_redirects,
        max_body_bytes=max_body,
    )
    resolver = StaticResolver(table or {"site.test": ["127.0.0.1"]})
    return SecureHttpClient(policy, inner_resolver=resolver)


async def test_get_follows_redirect_and_reads_body(servers):
    async def start(_):
        raise web.HTTPFound("/home")

    async def home(_):
        return web.Response(text="<title>Acme</title>", content_type="text/html")

    srv = await servers({"/": start, "/home": home})
    client = make_client([srv.port])
    try:
        resp = await client.request("GET", f"http://site.test:{srv.port}/", total_timeout_s=5)
    finally:
        await client.close()
    assert resp.status == 200
    assert resp.redirects == [f"http://site.test:{srv.port}/home"]
    assert b"Acme" in resp.body


async def test_redirect_to_internal_address_is_blocked(servers):
    async def start(_):
        raise web.HTTPFound("http://127.0.0.2/admin")

    srv = await servers({"/": start})
    client = make_client([srv.port, 80])
    try:
        with pytest.raises(SecureHttpError) as info:
            await client.request("GET", f"http://site.test:{srv.port}/", total_timeout_s=5)
    finally:
        await client.close()
    assert info.value.code == "BLOCKED_ADDRESS"


async def test_redirect_to_hostname_resolving_internally_is_blocked(servers):
    async def start(_):
        raise web.HTTPFound("http://internal.test:%d/" % srv.port)  # noqa: UP031

    srv = await servers({"/": start})
    client = make_client(
        [srv.port], table={"site.test": ["127.0.0.1"], "internal.test": ["127.0.0.3"]}
    )
    try:
        with pytest.raises(SecureHttpError) as info:
            await client.request("GET", f"http://site.test:{srv.port}/", total_timeout_s=5)
    finally:
        await client.close()
    assert info.value.code == "BLOCKED_ADDRESS"


async def test_dns_answer_with_any_internal_address_is_blocked(servers):
    """Rebinding/mixed answers: one bad address poisons the whole answer."""
    srv = await servers({"/": text_handler("ok")})
    client = make_client([srv.port], table={"site.test": ["127.0.0.1", "127.0.0.9"]})
    try:
        with pytest.raises(SecureHttpError) as info:
            await client.request("GET", f"http://site.test:{srv.port}/", total_timeout_s=5)
    finally:
        await client.close()
    assert info.value.code == "BLOCKED_ADDRESS"


async def test_real_policy_blocks_localhost_name(servers):
    srv = await servers({"/": text_handler("secret")})
    client = make_client(
        [srv.port], table={"localhost": ["127.0.0.1"]}, predicate=is_public_address
    )
    try:
        with pytest.raises(SecureHttpError) as info:
            await client.request("GET", f"http://localhost:{srv.port}/", total_timeout_s=5)
    finally:
        await client.close()
    assert info.value.code == "BLOCKED_ADDRESS"


async def test_cross_origin_redirect_drops_credentials(servers):
    seen = {}

    async def target(request):
        seen["auth"] = request.headers.get("Authorization")
        return web.Response(text="ok")

    dest = await servers({"/": target})

    async def start(_):
        raise web.HTTPFound(f"http://site.test:{dest.port}/")

    origin = await servers({"/": start})
    client = make_client([origin.port, dest.port])
    try:
        await client.request(
            "GET",
            f"http://site.test:{origin.port}/",
            headers={"Authorization": "Bearer t"},
            total_timeout_s=5,
        )
    finally:
        await client.close()
    assert seen["auth"] is None


async def test_redirect_limit(servers):
    async def loop(_):
        raise web.HTTPFound("/")

    srv = await servers({"/": loop})
    client = make_client([srv.port], max_redirects=3)
    try:
        with pytest.raises(SecureHttpError) as info:
            await client.request("GET", f"http://site.test:{srv.port}/", total_timeout_s=5)
    finally:
        await client.close()
    assert info.value.code == "TOO_MANY_REDIRECTS"


async def test_no_redirect_policy_returns_3xx_without_following(servers):
    async def start(_):
        raise web.HTTPFound("http://127.0.0.2/")

    srv = await servers({"/": start})
    client = make_client([srv.port], max_redirects=0)
    try:
        resp = await client.request("POST", f"http://site.test:{srv.port}/", total_timeout_s=5)
    finally:
        await client.close()
    assert resp.status == 302 and resp.redirects == []


async def test_total_timeout_is_enforced(servers):
    async def slow(_):
        await asyncio.sleep(5)
        return web.Response(text="late")

    srv = await servers({"/": slow})
    client = make_client([srv.port])
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        with pytest.raises(SecureHttpError) as info:
            await client.request("GET", f"http://site.test:{srv.port}/", total_timeout_s=0.5)
    finally:
        await client.close()
    assert info.value.code == "TIMEOUT"
    assert loop.time() - started < 2


async def test_large_body_is_truncated(servers):
    srv = await servers({"/": body_handler(b"x" * 5000)})
    client = make_client([srv.port], max_body=1000)
    try:
        resp = await client.request("GET", f"http://site.test:{srv.port}/", total_timeout_s=5)
    finally:
        await client.close()
    assert len(resp.body) == 1000 and resp.truncated


async def test_unresolvable_host_is_dns_failed():
    client = make_client([80])
    try:
        with pytest.raises(SecureHttpError) as info:
            await client.request("GET", "http://nowhere.test/", total_timeout_s=5)
    finally:
        await client.close()
    assert info.value.code == "DNS_FAILED"


async def test_multi_chunk_body_is_read_completely(servers):
    """Regression: StreamReader.read(n) returns after the first chunk; bodies must be complete."""

    async def chunked(request):
        response = web.StreamResponse()
        response.content_type = "text/html"
        await response.prepare(request)
        for part in (b"<html><head>", b"<title>Complete", b" Title</title>", b"</head></html>"):
            await response.write(part)
            await asyncio.sleep(0.05)
        await response.write_eof()
        return response

    srv = await servers({"/": chunked})
    client = make_client([srv.port])
    try:
        resp = await client.request("GET", f"http://site.test:{srv.port}/", total_timeout_s=5)
    finally:
        await client.close()
    assert resp.body == b"<html><head><title>Complete Title</title></head></html>"
    assert not resp.truncated


async def test_llm_transport_reads_multi_chunk_json_completely():
    from app.llm.transport import AiohttpJsonPoster

    async def chunked(request):
        response = web.StreamResponse()
        response.content_type = "application/json"
        await response.prepare(request)
        for part in (b'{"candidates": ', b'[{"content": {"parts": ', b'[{"text": "{}"}]}}]}'):
            await response.write(part)
            await asyncio.sleep(0.05)
        await response.write_eof()
        return response

    app = web.Application()
    app.router.add_post("/", chunked)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    poster = AiohttpJsonPoster()
    try:
        result = await poster(
            f"http://127.0.0.1:{server.port}/", headers={}, payload={}, timeout_s=5
        )
    finally:
        await poster.close()
        await server.close()
    assert json.loads(result.body)["candidates"][0]["content"]["parts"][0]["text"] == "{}"
