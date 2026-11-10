"""Tests for the TUI's connection policy (pooling + handshake retries)."""

from __future__ import annotations

import socket
import threading

import httpx
import pytest

from tui.client import BitMarketClient
from tui.remote_backend import RemoteBackend
from tui.transport import (
    AsyncConnectRetryTransport,
    ConnectRetryTransport,
    keepalive_socket_options,
)


def _pool(transport: object) -> object:
    """The httpcore pool behind one of our retry transports."""
    assert isinstance(transport, (AsyncConnectRetryTransport, ConnectRetryTransport))
    return transport._transport._pool  # type: ignore[attr-defined]


@pytest.mark.parametrize("kind", ["async", "sync"])
def test_default_clients_pool_and_time_out_per_policy(kind):
    # httpx drops ``limits=`` on the client when a transport is passed, so the
    # policy only takes effect if it reaches the pool itself.
    if kind == "async":
        http = BitMarketClient("https://h", "bmpat_x")._client
    else:
        http = RemoteBackend("https://h", "bmpat_x")._client
    pool = _pool(http._transport)
    assert pool._keepalive_expiry == 60.0
    assert pool._max_keepalive_connections == 10
    assert pool._retries == 0  # retried by our wrapper, with a flat pause
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in pool._socket_options
    assert http.timeout.connect == 1.5
    assert http.timeout.read == 30.0
    assert http._transport._retries == 5


def test_keepalive_options_apply_to_a_real_socket():
    sock = socket.socket()
    try:
        for level, name, value in keepalive_socket_options():
            sock.setsockopt(level, name, value)
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 1
    finally:
        sock.close()


class _LateServer:
    """A port that refuses connections until ``listen()``, then answers ``[]``."""

    def __init__(self) -> None:
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.port = probe.getsockname()[1]
        probe.close()  # nothing listens here yet -> connects are refused
        self.connections = 0
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def listen(self) -> None:
        if self._sock is not None:
            return
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", self.port))
        self._sock.listen(8)
        self._thread = threading.Thread(target=self._serve_one, daemon=True)
        self._thread.start()

    def _serve_one(self) -> None:
        assert self._sock is not None
        conn, _ = self._sock.accept()
        self.connections += 1
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(4096)
            conn.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: 2\r\n\r\n[]"
            )

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()
        if self._thread is not None:
            self._thread.join(timeout=5)


class _ListenAfterRefusal(httpx.AsyncBaseTransport, httpx.BaseTransport):
    """Real transport that opens the server once a real connect was refused."""

    def __init__(self, inner, server: _LateServer, listen: bool = True) -> None:
        self._inner = inner
        self._server = server
        self._listen = listen
        self.attempts = 0

    async def handle_async_request(self, request):
        self.attempts += 1
        try:
            return await self._inner.handle_async_request(request)
        except httpx.ConnectError:
            if self._listen:
                self._server.listen()
            raise

    def handle_request(self, request):
        self.attempts += 1
        try:
            return self._inner.handle_request(request)
        except httpx.ConnectError:
            if self._listen:
                self._server.listen()
            raise


async def test_async_client_retries_a_refused_handshake():
    server = _LateServer()
    probe = _ListenAfterRefusal(httpx.AsyncHTTPTransport(), server)
    http = httpx.AsyncClient(transport=AsyncConnectRetryTransport(probe, delay=0))
    client = BitMarketClient(f"http://127.0.0.1:{server.port}", "bmpat_x", client=http)
    try:
        assert await client.list_groups() == []
    finally:
        await http.aclose()
        server.close()
    assert probe.attempts == 2  # refused once, then served
    assert server.connections == 1


def test_sync_client_retries_a_refused_handshake():
    server = _LateServer()
    probe = _ListenAfterRefusal(httpx.HTTPTransport(), server)
    http = httpx.Client(transport=ConnectRetryTransport(probe, delay=0))
    try:
        resp = http.get(f"http://127.0.0.1:{server.port}/api/v1/market/quote")
    finally:
        http.close()
        server.close()
    assert resp.json() == []
    assert probe.attempts == 2
    assert server.connections == 1


def test_handshake_retries_are_bounded():
    server = _LateServer()  # never listens
    probe = _ListenAfterRefusal(httpx.HTTPTransport(), server, listen=False)
    http = httpx.Client(transport=ConnectRetryTransport(probe, retries=2, delay=0))
    try:
        with pytest.raises(httpx.ConnectError):
            http.get(f"http://127.0.0.1:{server.port}/")
    finally:
        http.close()
    assert probe.attempts == 3


def test_errors_after_the_handshake_are_not_retried():
    # The request has gone out once a connection exists, so a failure there
    # must surface rather than be re-sent.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def drop_after_request() -> None:
        conn, _ = listener.accept()
        conn.recv(4096)
        conn.close()

    thread = threading.Thread(target=drop_after_request, daemon=True)
    thread.start()
    probe = _ListenAfterRefusal(httpx.HTTPTransport(), _LateServer(), listen=False)
    http = httpx.Client(transport=ConnectRetryTransport(probe, delay=0))
    try:
        with pytest.raises(httpx.RemoteProtocolError):
            http.get(f"http://127.0.0.1:{port}/")
    finally:
        http.close()
        listener.close()
        thread.join(timeout=5)
    assert probe.attempts == 1
