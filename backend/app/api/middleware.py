"""Pure-ASGI middleware: request context/access log/last-resort 500, and body-size limits.

Pure ASGI (not BaseHTTPMiddleware) so SSE streaming responses pass through unbuffered.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.errors import error_body
from app.observability.context import accept_or_create_request_id, request_id_var

logger = logging.getLogger("app.access")

REQUEST_ID_HEADER = b"x-request-id"


async def _send_json(send: Send, status: int, body: dict[str, Any], request_id: str) -> None:
    payload = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
                (REQUEST_ID_HEADER, request_id.encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


class RequestContextMiddleware:
    """Assigns a request ID, echoes it in ``X-Request-ID``, logs one access line per request,
    and converts any unhandled exception into the standard 500 envelope (no stack trace)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = dict(scope.get("headers") or []).get(REQUEST_ID_HEADER)
        request_id = accept_or_create_request_id(incoming.decode("latin-1") if incoming else None)
        request_id_var.set(request_id)
        started = time.perf_counter()
        status_holder = {"status": 500, "started": False}

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                status_holder["started"] = True
                headers = [h for h in message.get("headers", []) if h[0] != REQUEST_ID_HEADER]
                headers.append((REQUEST_ID_HEADER, request_id.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            logger.exception("unhandled error", extra={"path": scope.get("path")})
            if not status_holder["started"]:
                status_holder["status"] = 500
                await _send_json(
                    send,
                    500,
                    error_body("INTERNAL_ERROR", "An unexpected error occurred."),
                    request_id,
                )
        finally:
            logger.info(
                "request",
                extra={
                    "method": scope.get("method"),
                    "path": scope.get("path"),  # path only: query strings may carry tokens
                    "status": status_holder["status"],
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )


class _BodyTooLarge(Exception):
    pass


class BodySizeLimitMiddleware:
    """Rejects request bodies over the configured limit with 413 before the app reads them.

    Checks ``Content-Length`` up front and also counts streamed (chunked) bytes.
    ``/api/batches`` uploads get the larger CSV limit; everything else the JSON limit.
    """

    def __init__(self, app: ASGIApp, *, json_limit: int, upload_limit: int) -> None:
        self.app = app
        self.json_limit = json_limit
        self.upload_limit = upload_limit

    def _limit_for(self, path: str) -> int:
        # Multipart overhead allowance on top of the 1 MiB CSV file limit.
        if path.rstrip("/") == "/api/batches":
            return self.upload_limit + 64 * 1024
        return self.json_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") not in {"POST", "PUT", "PATCH"}:
            await self.app(scope, receive, send)
            return

        limit = self._limit_for(scope.get("path", ""))
        request_id = request_id_var.get() or ""
        length = dict(scope.get("headers") or []).get(b"content-length")
        if length is not None:
            try:
                declared = int(length)
            except ValueError:
                declared = None
            if declared is not None and declared > limit:
                await self._reject(send, limit, request_id)
                return

        received = 0
        started = False

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _BodyTooLarge
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, tracking_send)
        except _BodyTooLarge:
            if not started:
                await self._reject(send, limit, request_id)

    @staticmethod
    async def _reject(send: Send, limit: int, request_id: str) -> None:
        await _send_json(
            send,
            413,
            error_body("PAYLOAD_TOO_LARGE", f"Request body exceeds {limit} bytes."),
            request_id,
        )
