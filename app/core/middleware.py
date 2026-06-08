"""Request-timing middleware: correlation id + one ``http.request`` line.

Resolves a ``request_id`` (reusing an inbound ``X-Request-ID`` header when
present, otherwise generating one), binds it into ``structlog`` contextvars so
every inner timing line carries it, and emits exactly one ``http.request``
timing line per request at ``info``. The binding is always cleared afterwards so
it never leaks into an unrelated request.
"""

from __future__ import annotations

import time
import uuid

import structlog
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_REQUEST_ID_HEADER = b"x-request-id"
#: Cap on a reused inbound id; it is an opaque correlation string only.
_MAX_REQUEST_ID_LEN = 128

logger = structlog.get_logger("timing")


def _inbound_request_id(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == _REQUEST_ID_HEADER:
            decoded = value.decode("latin-1").strip()
            if decoded:
                return decoded[:_MAX_REQUEST_ID_LEN]
    return None


class RequestTimingMiddleware:
    """Pure-ASGI middleware so it sees the final response status."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        request_id = _inbound_request_id(scope) or uuid.uuid4().hex
        structlog.contextvars.bind_contextvars(request_id=request_id)

        status_code = 500
        start = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = message.setdefault("headers", [])
                headers.append((_REQUEST_ID_HEADER, request_id.encode("latin-1")))
            await send(message)

        try:
            await self._app(scope, receive, send_wrapper)
        finally:
            duration_ms = round((time.perf_counter() - start) * 1000)
            logger.info(
                "timing",
                op="http.request",
                method=scope.get("method", ""),
                path=scope.get("path", ""),
                status=status_code,
                duration_ms=duration_ms,
                outcome="ok" if status_code < 500 else "error",
            )
            structlog.contextvars.unbind_contextvars("request_id")
