"""Connection policy shared by the TUI's two HTTP clients.

The API host silently drops a large share of inbound SYNs in bursts (a fresh
connect fails 28-68% of the time with no RST, while an established connection
answers in 13-20ms; see commit fce762e). Every rule here serves one of two aims:

* **Open fewer connections.** The TUI talks to the server in sparse bursts, so
  with httpx's default 5s ``keepalive_expiry`` nearly every burst found its
  pooled connection gone and paid for a new handshake. Pooled connections now
  stay usable for 60s -- below nginx's ``keepalive_timeout 120s``
  (``deploy/nginx/bit-market.conf.template``), so the client normally retires
  an idle connection before the server closes it, avoiding the usual
  idle-timeout mismatch where a request is written into a connection the
  server is tearing down.
* **Give up on a dropped handshake quickly and try again.** A short connect
  timeout with more attempts beats one long wait on a SYN that is never
  answered.

Worst case when every TCP handshake to a single address is silently dropped
(a blackholed SYN):

* now:    6 attempts x 1.5s + 5 pauses x 0.25s = **10.25s**
* before: 4 attempts x 5s + httpcore backoff (0 + 0.5 + 1s) = 21.5s

That is the budget of the TCP connect phase only, not a deadline on the whole
request: httpx times the TCP connect and the TLS handshake separately (1.5s
each), DNS may yield several addresses to try, and pool/write/read waits come
on top.

The shorter budget is a deliberate trade, not free. How many SYNs an attempt
sends depends on the kernel. With classic exponential SYN retransmits (after
1s, then 3s) a 1.5s attempt sends 2 and a 5s attempt sent 3, so old and new
both send 12; under independent per-SYN loss that model gives equal odds of
getting through and a shorter expected wait. Modern Linux retransmits the
first SYNs linearly, about once a second (``net.ipv4.tcp_syn_linear_timeouts``),
so a 1.5s attempt still sends about 2 but a 5s attempt sent about 5, about 20
over the old budget: the new budget sends fewer SYNs, gives up earlier and
under sustained loss fails more often. A drop burst longer than ~10s now
surfaces as an error the TUI reports (the next action tries again) instead of
a 20s stall. Real loss on the host is bursty and correlated, so neither model
predicts production success rates.

The retries live in :class:`AsyncConnectRetryTransport` /
:class:`ConnectRetryTransport` rather than in httpcore's ``retries=``, because
httpcore's backoff is a hard-coded exponential (0, 0.5, 1, 2, 4s): five retries
would spend 7.5s sleeping and leave the worst case at 16.5s. Only
``httpx.ConnectError`` / ``httpx.ConnectTimeout`` are retried. With httpx's
stock transports both are raised while the connection is being established,
before any byte of the request is written, so re-sending is safe for every
method.
"""

from __future__ import annotations

import asyncio
import socket
import sys
import time

import httpx

#: Budget for one TCP connect attempt (httpx applies the same value again,
#: separately, to the TLS handshake). Long enough for the kernel's first SYN
#: retransmit at about 1s, short enough to move on to a fresh attempt soon after.
CONNECT_TIMEOUT = 1.5

#: Extra attempts after the first failed handshake.
CONNECT_RETRIES = 5

#: Pause between handshake attempts. Flat and short: the attempt itself has
#: already waited 1.5s, so an exponential backoff on top only adds latency.
CONNECT_RETRY_DELAY = 0.25

#: The read leg stays generous because market endpoints do real upstream work.
HTTP_TIMEOUT = httpx.Timeout(connect=CONNECT_TIMEOUT, read=30.0, write=10.0, pool=5.0)

#: Keep idle connections for 60s, below nginx's 120s ``keepalive_timeout``.
#: The TUI never has more than a handful of requests in flight (a few worker
#: threads plus the async client), so 10 idle connections cover a whole burst.
#: ``max_connections`` stays at httpx's default: a lower cap would turn a
#: burst into pool waits that fail with ``PoolTimeout``.
HTTP_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=10, keepalive_expiry=60.0)

#: TCP keepalive on pooled sockets: first probe after 20s idle, then every 5s,
#: give up after 3 unanswered probes. On Linux and macOS a peer that vanished is
#: then noticed after about 35s idle, before the 60s pool expiry, which makes it
#: less likely that a request goes into a dead socket and waits out the 30s read
#: timeout. It cannot rule that out: a peer lost shortly before a request, or a
#: server that still ACKs but hangs, is only caught by the read timeout.
#: Windows gets ``SO_KEEPALIVE`` with the OS default timings. Only Linux has
#: been exercised; macOS and Windows are untested.
_KEEPALIVE_IDLE = 20
_KEEPALIVE_INTERVAL = 5
_KEEPALIVE_COUNT = 3

_RETRYABLE = (httpx.ConnectError, httpx.ConnectTimeout)


def keepalive_socket_options() -> list[tuple[int, int, int]]:
    """``socket_options`` enabling TCP keepalive with the timings above.

    ``SO_KEEPALIVE`` exists everywhere. The timing knobs are set only on Linux
    and macOS, where macOS names the idle time ``TCP_KEEPALIVE``. Elsewhere
    (Windows included) only ``SO_KEEPALIVE`` is set and the OS defaults apply.
    """
    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    if sys.platform.startswith("linux"):
        idle = getattr(socket, "TCP_KEEPIDLE", None)
    elif sys.platform == "darwin":
        idle = getattr(socket, "TCP_KEEPALIVE", None)
    else:
        return options
    for name, value in (
        (idle, _KEEPALIVE_IDLE),
        (getattr(socket, "TCP_KEEPINTVL", None), _KEEPALIVE_INTERVAL),
        (getattr(socket, "TCP_KEEPCNT", None), _KEEPALIVE_COUNT),
    ):
        if name is not None:
            options.append((socket.IPPROTO_TCP, name, value))
    return options


class AsyncConnectRetryTransport(httpx.AsyncBaseTransport):
    """Retry a request whose connection could not be established."""

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport,
        *,
        retries: int = CONNECT_RETRIES,
        delay: float = CONNECT_RETRY_DELAY,
    ) -> None:
        self._transport = transport
        self._retries = retries
        self._delay = delay

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        attempt = 0
        while True:
            try:
                return await self._transport.handle_async_request(request)
            except _RETRYABLE:
                if attempt >= self._retries:
                    raise
            attempt += 1
            await asyncio.sleep(self._delay)

    async def aclose(self) -> None:
        await self._transport.aclose()


class ConnectRetryTransport(httpx.BaseTransport):
    """Synchronous twin of :class:`AsyncConnectRetryTransport`."""

    def __init__(
        self,
        transport: httpx.BaseTransport,
        *,
        retries: int = CONNECT_RETRIES,
        delay: float = CONNECT_RETRY_DELAY,
    ) -> None:
        self._transport = transport
        self._retries = retries
        self._delay = delay

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        attempt = 0
        while True:
            try:
                return self._transport.handle_request(request)
            except _RETRYABLE:
                if attempt >= self._retries:
                    raise
            attempt += 1
            time.sleep(self._delay)

    def close(self) -> None:
        self._transport.close()


def async_transport() -> AsyncConnectRetryTransport:
    """The pooled, connect-retrying transport for ``httpx.AsyncClient``.

    Limits go on the transport, not the client: httpx ignores
    ``AsyncClient(limits=...)`` when a ``transport`` is passed.
    """
    inner = httpx.AsyncHTTPTransport(limits=HTTP_LIMITS, socket_options=keepalive_socket_options())
    return AsyncConnectRetryTransport(inner)


def sync_transport() -> ConnectRetryTransport:
    """The pooled, connect-retrying transport for ``httpx.Client``."""
    inner = httpx.HTTPTransport(limits=HTTP_LIMITS, socket_options=keepalive_socket_options())
    return ConnectRetryTransport(inner)
