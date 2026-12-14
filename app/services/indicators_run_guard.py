"""Bounded execution guard, sealed watchdog pool, and syscall-fenced network backend.

Implements openspec ``daily-indicator-snapshots`` Task 3.4 (design D8):

- :class:`RunGuard`: per-attempt run deadline, committed-lease local validity
  (``committed_lease_until - 15 s``, never extrapolated from ack arrival time),
  cancellation, and exclusive per-run transport lifecycle.
- :class:`Attempt`: per-HTTP-attempt single absolute deadline
  ``min(guard deadline, now + 30 s)`` bound via :class:`contextvars.ContextVar`,
  request-level socket watchdog, and pre-reuse disarm.
- :class:`Fence`: pool-level I/O fence sharing ``Fence.lock`` across sealing,
  socket registration/replacement (TLS), attempt firing, and every pre-syscall
  admission check (no ``connect`` / ``send`` / ``recv`` / ``do_handshake`` can
  run after ``seal()``).
- :class:`SealedWatchdogPool` + :class:`SealedPoolRequest`: ``httpcore 1.0.9``
  ``ConnectionPool`` subclass with ``_closed`` sealing under
  ``_optional_thread_lock``, seal-aware ``_assign_requests_to_connections``,
  clean queued-waiter wakeup via ``PoolClosed`` (never native ``AssertionError``),
  and per-iteration absolute timeout recomputation.
- :class:`WatchdogBackend` + :class:`WatchdogStream`: bounded DNS resolver pool
  (<= 2 workers, fail-fast when full), non-blocking TCP connect, non-blocking
  TLS handshake with atomic socket-registration replacement, and per-call socket
  registration for reused keepalive streams.
"""

from __future__ import annotations

import contextvars
import errno
import os
import select
import selectors
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any, Literal, Self

import httpcore
import httpx
from httpcore._backends.base import SOCKET_OPTION, NetworkBackend, NetworkStream
from httpcore._exceptions import (
    ConnectError,
    ConnectionNotAvailable,
    ConnectTimeout,
    PoolTimeout,
    ReadError,
    ReadTimeout,
    UnsupportedProtocol,
    WriteError,
    WriteTimeout,
)
from httpcore._sync.connection_pool import PoolByteStream, PoolRequest
from httpcore._utils import is_socket_readable

#: Safety margin subtracted from committed DB ``lease_until`` (design D8).
LEASE_SAFETY_MARGIN_S = 15.0

#: Per-HTTP-attempt timeout cap in seconds (design D8).
DEFAULT_ATTEMPT_TIMEOUT_S = 30.0

#: Maximum non-blocking poll slice for DNS, TCP connect, TLS handshake, and I/O.
IO_POLL_INTERVAL_S = 0.1

#: Maximum concurrent blocking ``getaddrinfo`` calls (design D8).
DNS_RESOLVER_MAX_WORKERS = 2

#: Exclusive scan pool connection cap (= scan executor thread count; design D8).
DEFAULT_SCAN_MAX_CONNECTIONS = 2


# ------------------------------------------------------------------ exceptions


class RunAborted(RuntimeError):
    """Raised when a scan run or HTTP attempt is aborted by deadline, lease, or cancel."""

    def __init__(self, reason: str = "cancelled", message: str | None = None) -> None:
        self.reason = reason
        super().__init__(message or reason)


class PoolClosed(RunAborted):
    """Raised when a request hits a sealed :class:`SealedWatchdogPool` (run-level stop)."""

    def __init__(self, message: str = "pool_closed") -> None:
        super().__init__(reason="pool_closed", message=message)


class ResponseTooLarge(RuntimeError):
    """Raised when a scan response exceeds the 8 MiB raw or 32 MiB decoded bound."""


# ----------------------------------------------------------------- contextvar

_CURRENT_ATTEMPT: contextvars.ContextVar[Attempt | None] = contextvars.ContextVar(
    "daily_indicator_attempt", default=None
)


def get_current_attempt() -> Attempt | None:
    """Return the active :class:`Attempt` bound to the current execution context, or ``None``."""
    return _CURRENT_ATTEMPT.get()


# ------------------------------------------------------------------- helpers


def _to_naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _default_wall_clock() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _shutdown_and_close_socket(sock: socket.socket) -> None:
    """Forcefully interrupt any blocked syscall on ``sock`` via ``SHUT_RDWR`` then ``close``."""
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    with suppress(OSError):
        sock.close()


# ------------------------------------------------------- bounded DNS resolver


class BoundedDnsResolver:
    """Bounded ``getaddrinfo`` worker pool (<= 2 workers) that fails immediately when full."""

    def __init__(
        self,
        *,
        max_workers: int = DNS_RESOLVER_MAX_WORKERS,
        resolver_fn: Callable[..., list[Any]] | None = None,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        self._max_workers = max_workers
        self._resolver_fn = resolver_fn or socket.getaddrinfo
        self._slots = threading.BoundedSemaphore(max_workers)
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="bm-scan-dns"
        )

    def submit(self, host: str, port: int) -> Future[list[Any]]:
        """Submit a ``getaddrinfo`` lookup or raise :class:`RunAborted` immediately if full."""
        if not self._slots.acquire(blocking=False):
            raise RunAborted("dns_pool_full", "DNS resolver pool saturated")

        def _work() -> list[Any]:
            try:
                return list(self._resolver_fn(host, port, type=socket.SOCK_STREAM))
            finally:
                self._slots.release()

        try:
            return self._executor.submit(_work)
        except BaseException:
            self._slots.release()
            raise

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)


_default_dns_resolver: BoundedDnsResolver | None = None
_default_dns_lock = threading.Lock()


def get_default_dns_resolver() -> BoundedDnsResolver:
    global _default_dns_resolver
    if _default_dns_resolver is None:
        with _default_dns_lock:
            if _default_dns_resolver is None:
                _default_dns_resolver = BoundedDnsResolver(max_workers=DNS_RESOLVER_MAX_WORKERS)
    return _default_dns_resolver


# ------------------------------------------------------------ pool I/O fence


class Fence:
    """Pool-level syscall admission fence shared with :class:`Attempt` and :class:`RunGuard`.

    ``Fence.lock`` serializes sealing, socket registration, TLS socket replacement,
    attempt firing, and every pre-syscall admission re-check (design D8).
    """

    def __init__(self, *, lock: threading.Lock | None = None) -> None:
        self.lock: threading.Lock = lock if lock is not None else threading.Lock()
        self.sealed: bool = False
        self.sockets: set[socket.socket] = set()

    def check_open_locked(self, attempt: Attempt | None = None) -> None:
        """Verify under ``self.lock`` that neither the pool fence nor ``attempt`` has tripped."""
        if self.sealed:
            raise PoolClosed("pool_closed")
        if attempt is not None:
            attempt.check_armed_locked()

    def register_locked(
        self, sock: socket.socket, attempt: Attempt | None = None
    ) -> None:
        """Atomically verify admission and register ``sock`` under ``self.lock``.

        If the pool is already sealed or ``attempt`` already fired, shuts down
        and closes ``sock`` immediately and raises :class:`PoolClosed` / :class:`RunAborted`.
        """
        if self.sealed:
            _shutdown_and_close_socket(sock)
            raise PoolClosed("pool_closed")
        if attempt is not None:
            try:
                attempt.register_locked(sock)
            except BaseException:
                _shutdown_and_close_socket(sock)
                raise
        self.sockets.add(sock)

    def replace_locked(
        self,
        old_sock: socket.socket,
        new_sock: socket.socket,
        attempt: Attempt | None = None,
    ) -> None:
        """Atomically replace ``old_sock`` with wrapped TLS ``new_sock`` under ``self.lock``."""
        self.sockets.discard(old_sock)
        if self.sealed:
            if attempt is not None:
                attempt.discard_locked(old_sock)
            _shutdown_and_close_socket(new_sock)
            raise PoolClosed("pool_closed")
        if attempt is not None:
            try:
                attempt.replace_locked(old_sock, new_sock)
            except BaseException:
                _shutdown_and_close_socket(new_sock)
                raise
        self.sockets.add(new_sock)

    def unregister(self, sock: socket.socket) -> None:
        with self.lock:
            self.sockets.discard(sock)

    def seal_and_drain(self) -> list[socket.socket]:
        """Seal the fence under ``self.lock``, drain all sockets, and shut them down outside the lock."""
        with self.lock:
            self.sealed = True
            socks = list(self.sockets)
            self.sockets.clear()
        for sock in socks:
            _shutdown_and_close_socket(sock)
        return socks


# ----------------------------------------------------------- request attempt


class Attempt:
    """Single HTTP attempt watchdog bound to one absolute ``attempt_deadline`` (D8).

    States: ``"armed"`` -> ``"fired"`` (request/run abort) or ``"disarmed"``
    (clean completion before connection reuse).
    """

    def __init__(
        self,
        guard: RunGuard,
        attempt_deadline: float,
        *,
        run_level_bound: bool,
        lock: threading.Lock,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.guard = guard
        self.attempt_deadline = attempt_deadline
        self.run_level_bound = run_level_bound
        self._lock = lock
        self._clock = clock
        self.state: Literal["armed", "fired", "disarmed"] = "armed"
        self.fire_reason: str | None = None
        self.sockets: set[socket.socket] = set()
        self._waiters: set[SealedPoolRequest] = set()
        self._timer: threading.Timer | None = None
        self._ctx_token: contextvars.Token[Attempt | None] | None = None

        delay = max(0.0, attempt_deadline - clock())
        if delay <= 0.0:
            self.fire("timeout" if run_level_bound else "attempt_timeout")
        else:
            timer = threading.Timer(delay, self._on_timer)
            timer.daemon = True
            self._timer = timer
            timer.start()

    @property
    def is_fired(self) -> bool:
        with self._lock:
            return self.state == "fired"

    def _on_timer(self) -> None:
        if self.run_level_bound and self.guard.remaining() <= 0.0:
            # Run-level deadline arrived -> escalate to run-level pool seal.
            self.fire("timeout")
            self.guard.close_transports()
        else:
            # Request-level 30s attempt deadline -> fire ONLY this attempt (pool stays open).
            self.fire("attempt_timeout")

    def remaining(self) -> float:
        return max(0.0, min(self.attempt_deadline - self._clock(), self.guard.remaining()))

    def check_armed_locked(self) -> None:
        """Must be called with ``self._lock`` held."""
        if self.state == "fired":
            raise RunAborted(self.fire_reason or "attempt_timeout")
        if self.guard._cancelled:
            raise RunAborted(self.guard._cancel_reason or "cancelled")
        if self.state == "armed" and self._clock() >= self.attempt_deadline:
            raise RunAborted("timeout" if self.run_level_bound else "attempt_timeout")

    def check(self) -> None:
        with self._lock:
            self.check_armed_locked()
        self.guard.check()

    def register_waiter(self, pool_request: SealedPoolRequest) -> None:
        """Atomically register a checkout waiter; fails immediately if fired/expired."""
        with self._lock:
            self.check_armed_locked()
            if self.state == "armed":
                self._waiters.add(pool_request)

    def unregister_waiter(self, pool_request: SealedPoolRequest) -> None:
        with self._lock:
            self._waiters.discard(pool_request)

    def register_locked(self, sock: socket.socket) -> None:
        """Register ``sock`` under ``self._lock``; raises :class:`RunAborted` if already fired."""
        if self.state == "fired":
            raise RunAborted(self.fire_reason or "attempt_timeout")
        if self.guard._cancelled:
            raise RunAborted(self.guard._cancel_reason or "cancelled")
        if self.state == "armed":
            self.sockets.add(sock)

    def register(self, sock: socket.socket) -> None:
        """Atomically register ``sock``; if already fired, immediately close it and raise."""
        with self._lock:
            if self.state == "fired" or self.guard._cancelled:
                reason = self.fire_reason or self.guard._cancel_reason or "attempt_timeout"
                failed = True
            else:
                failed = False
                if self.state == "armed":
                    self.sockets.add(sock)
        if failed:
            _shutdown_and_close_socket(sock)
            raise RunAborted(reason)

    def replace_locked(self, old_sock: socket.socket, new_sock: socket.socket) -> None:
        """Atomically replace ``old_sock`` with ``new_sock`` under ``self._lock`` (TLS wrap)."""
        self.sockets.discard(old_sock)
        self.register_locked(new_sock)

    def replace(self, old_sock: socket.socket, new_sock: socket.socket) -> None:
        with self._lock:
            self.sockets.discard(old_sock)
            if self.state == "fired" or self.guard._cancelled:
                reason = self.fire_reason or self.guard._cancel_reason or "attempt_timeout"
                failed = True
            else:
                failed = False
                if self.state == "armed":
                    self.sockets.add(new_sock)
        if failed:
            _shutdown_and_close_socket(new_sock)
            raise RunAborted(reason)

    def discard_locked(self, sock: socket.socket) -> None:
        self.sockets.discard(sock)

    def fire(self, reason: str = "attempt_timeout") -> list[socket.socket]:
        """Fire ONLY this attempt's watchdog: mark ``fired``, wake waiters, shut down sockets."""
        with self._lock:
            if self.state != "armed":
                return []
            self.state = "fired"
            self.fire_reason = reason
            timer = self._timer
            self._timer = None
            socks = list(self.sockets)
            self.sockets.clear()
            waiters = list(self._waiters)
            self._waiters.clear()
        if timer is not None:
            timer.cancel()
        wake_exc: BaseException = (
            PoolClosed("pool_closed")
            if (self.run_level_bound or reason != "attempt_timeout")
            else PoolTimeout()
        )
        for waiter in waiters:
            waiter.fail(wake_exc)
        for sock in socks:
            _shutdown_and_close_socket(sock)
        return socks

    def disarm(self) -> bool:
        """Disarm watchdog and clear registry BEFORE connection return/reuse.

        Returns ``True`` if the attempt had ALREADY ``fired`` (caller must close
        the connection and never return it to the pool), else ``False``.
        """
        with self._lock:
            was_fired = self.state == "fired"
            if self.state == "armed":
                self.state = "disarmed"
            timer = self._timer
            self._timer = None
            self.sockets.clear()
            self._waiters.clear()
            self.guard._active_attempts.discard(self)
        if timer is not None:
            timer.cancel()
        return was_fired

    def __enter__(self) -> Self:
        self._ctx_token = _CURRENT_ATTEMPT.set(self)
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        try:
            self.disarm()
        finally:
            if self._ctx_token is not None:
                _CURRENT_ATTEMPT.reset(self._ctx_token)
                self._ctx_token = None


# ----------------------------------------- syscall-fenced stream & backend


def _compute_op_deadline(
    per_call_timeout: float | None,
    attempt: Attempt | None,
    guard: RunGuard | None,
    clock: Callable[[], float],
) -> tuple[float | None, bool]:
    """Return ``(deadline_mono, is_abort_bound)`` combining per-call & guard/attempt caps.

    ``is_abort_bound`` is ``True`` when the deadline comes from ``attempt`` or
    ``guard`` rather than a shorter per-call timeout.
    """
    now = clock()
    per_call_dl = (now + per_call_timeout) if per_call_timeout is not None else None
    abort_dl: float | None = None
    if attempt is not None:
        abort_dl = attempt.attempt_deadline
    if guard is not None:
        guard_dl = now + guard.remaining()
        abort_dl = guard_dl if abort_dl is None else min(abort_dl, guard_dl)

    if abort_dl is None:
        return (per_call_dl, False)
    if per_call_dl is None or abort_dl <= per_call_dl:
        return (abort_dl, True)
    return (per_call_dl, False)


def _select_wait(
    sock: socket.socket,
    want: Literal["read", "write"],
    timeout: float,
) -> bool:
    """Wait outside ``Fence.lock`` for ``sock`` readiness without the 1024-fd select cap."""
    fd = sock.fileno()
    if fd < 0:
        raise ValueError("socket is closed")
    poll_cls = getattr(select, "poll", None)
    if poll_cls is not None:
        poller = poll_cls()
        mask = select.POLLIN if want == "read" else select.POLLOUT
        poller.register(fd, mask)
        events = poller.poll(max(0.0, timeout) * 1000.0)
        if not events:
            return False
        if any(ev & select.POLLNVAL for _, ev in events):
            raise ValueError("invalid socket file descriptor")
        return True
    selector = selectors.DefaultSelector()
    try:
        ev_mask = selectors.EVENT_READ if want == "read" else selectors.EVENT_WRITE
        selector.register(fd, ev_mask)
        return bool(selector.select(timeout=max(0.0, timeout)))
    finally:
        selector.close()


class WatchdogStream(NetworkStream):
    """Non-blocking socket stream with per-syscall ``Fence.lock`` admission & registration."""

    def __init__(
        self,
        sock: socket.socket,
        *,
        fence: Fence,
        guard: RunGuard | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sock = sock
        self._fence = fence
        self._guard = guard
        self._clock = clock

    def _admit_and_register_locked(self, attempt: Attempt | None) -> None:
        """Must be called with ``self._fence.lock`` held."""
        self._fence.check_open_locked(attempt)
        self._fence.sockets.add(self._sock)
        if attempt is not None:
            attempt.register_locked(self._sock)

    def _raise_timeout(
        self,
        is_abort_bound: bool,
        attempt: Attempt | None,
        timeout_exc: type[Exception],
    ) -> None:
        with self._fence.lock:
            self._fence.check_open_locked(attempt)
        if is_abort_bound:
            if self._guard is not None and (
                self._guard.is_cancelled or self._guard.remaining() <= 0.0
            ):
                self._guard.close_transports()
                raise RunAborted("timeout")
            if attempt is not None:
                attempt.fire("attempt_timeout")
                raise RunAborted("attempt_timeout")
            raise RunAborted("timeout")
        raise timeout_exc()

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        attempt = get_current_attempt()
        eff_dl, abort_bound = _compute_op_deadline(timeout, attempt, self._guard, self._clock)
        while True:
            if eff_dl is not None and self._clock() >= eff_dl:
                self._raise_timeout(abort_bound, attempt, ReadTimeout)
            want: Literal["read", "write"] = "read"
            with self._fence.lock:
                self._admit_and_register_locked(attempt)
                try:
                    return self._sock.recv(max_bytes)
                except ssl.SSLWantReadError:
                    want = "read"
                except ssl.SSLWantWriteError:
                    want = "write"
                except BlockingIOError:
                    want = "read"
                except OSError as exc:
                    self._fence.check_open_locked(attempt)
                    raise ReadError(exc) from exc

            slice_s = IO_POLL_INTERVAL_S
            if eff_dl is not None:
                rem = eff_dl - self._clock()
                if rem <= 0.0:
                    self._raise_timeout(abort_bound, attempt, ReadTimeout)
                slice_s = min(slice_s, rem)
            try:
                _select_wait(self._sock, want, slice_s)
            except (OSError, ValueError) as exc:
                with self._fence.lock:
                    self._fence.check_open_locked(attempt)
                raise ReadError(exc) from exc

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if not buffer:
            return
        attempt = get_current_attempt()
        eff_dl, abort_bound = _compute_op_deadline(timeout, attempt, self._guard, self._clock)
        view = memoryview(buffer)
        sent_total = 0
        total_len = len(view)
        while sent_total < total_len:
            if eff_dl is not None and self._clock() >= eff_dl:
                self._raise_timeout(abort_bound, attempt, WriteTimeout)
            want: Literal["read", "write"] = "write"
            with self._fence.lock:
                self._admit_and_register_locked(attempt)
                try:
                    n = self._sock.send(view[sent_total:])
                    if n <= 0:
                        raise WriteError("socket connection broken during write")
                    sent_total += n
                    continue
                except ssl.SSLWantWriteError:
                    want = "write"
                except ssl.SSLWantReadError:
                    want = "read"
                except BlockingIOError:
                    want = "write"
                except OSError as exc:
                    self._fence.check_open_locked(attempt)
                    raise WriteError(exc) from exc

            slice_s = IO_POLL_INTERVAL_S
            if eff_dl is not None:
                rem = eff_dl - self._clock()
                if rem <= 0.0:
                    self._raise_timeout(abort_bound, attempt, WriteTimeout)
                slice_s = min(slice_s, rem)
            try:
                _select_wait(self._sock, want, slice_s)
            except (OSError, ValueError) as exc:
                with self._fence.lock:
                    self._fence.check_open_locked(attempt)
                raise WriteError(exc) from exc

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> NetworkStream:
        attempt = get_current_attempt()
        try:
            eff_dl, abort_bound = _compute_op_deadline(timeout, attempt, self._guard, self._clock)
            if eff_dl is not None and self._clock() >= eff_dl:
                self._raise_timeout(abort_bound, attempt, ConnectTimeout)

            # Wrap socket with do_handshake_on_connect=False and atomically replace registration.
            with self._fence.lock:
                self._admit_and_register_locked(attempt)
                old_sock = self._sock
                try:
                    tls_sock = ssl_context.wrap_socket(
                        old_sock,
                        server_hostname=server_hostname,
                        do_handshake_on_connect=False,
                    )
                    tls_sock.setblocking(False)
                except OSError as exc:
                    self._fence.check_open_locked(attempt)
                    raise ConnectError(exc) from exc
                self._fence.replace_locked(old_sock, tls_sock, attempt)
                self._sock = tls_sock

            # Non-blocking handshake loop with pre-syscall Fence.lock checks & <=100ms poll waits.
            while True:
                if eff_dl is not None and self._clock() >= eff_dl:
                    self._raise_timeout(abort_bound, attempt, ConnectTimeout)
                want: Literal["read", "write"] = "read"
                with self._fence.lock:
                    self._admit_and_register_locked(attempt)
                    try:
                        self._sock.do_handshake()  # type: ignore[attr-defined]
                        return WatchdogStream(
                            self._sock,
                            fence=self._fence,
                            guard=self._guard,
                            clock=self._clock,
                        )
                    except ssl.SSLWantReadError:
                        want = "read"
                    except ssl.SSLWantWriteError:
                        want = "write"
                    except OSError as exc:
                        self._fence.check_open_locked(attempt)
                        raise ConnectError(exc) from exc

                slice_s = IO_POLL_INTERVAL_S
                if eff_dl is not None:
                    rem = eff_dl - self._clock()
                    if rem <= 0.0:
                        self._raise_timeout(abort_bound, attempt, ConnectTimeout)
                    slice_s = min(slice_s, rem)
                try:
                    _select_wait(self._sock, want, slice_s)
                except (OSError, ValueError) as exc:
                    with self._fence.lock:
                        self._fence.check_open_locked(attempt)
                    raise ConnectError(exc) from exc
        except BaseException:
            with self._fence.lock:
                self._fence.sockets.discard(self._sock)
                if attempt is not None:
                    attempt.discard_locked(self._sock)
            _shutdown_and_close_socket(self._sock)
            raise

    def close(self) -> None:
        self._fence.unregister(self._sock)
        _shutdown_and_close_socket(self._sock)

    def get_extra_info(self, info: str) -> Any:
        if info == "ssl_object" and isinstance(self._sock, ssl.SSLSocket):
            return self._sock._sslobj  # type: ignore[attr-defined]
        if info == "client_addr":
            return self._sock.getsockname()
        if info == "server_addr":
            return self._sock.getpeername()
        if info == "socket":
            return self._sock
        if info == "is_readable":
            try:
                return is_socket_readable(self._sock)
            except (OSError, ValueError):
                return True
        return None


class WatchdogBackend(NetworkBackend):
    """Syscall-fenced synchronous ``httpcore.NetworkBackend`` for exclusive scan pools (D8)."""

    def __init__(
        self,
        *,
        fence: Fence,
        guard: RunGuard | None = None,
        dns_resolver: BoundedDnsResolver | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fence = fence
        self._guard = guard
        self._dns = dns_resolver or get_default_dns_resolver()
        self._clock = clock

    def _resolve_host(
        self,
        host: str,
        port: int,
        eff_dl: float | None,
        abort_bound: bool,
        attempt: Attempt | None,
    ) -> list[Any]:
        fut = self._dns.submit(host, port)
        while True:
            with self._fence.lock:
                self._fence.check_open_locked(attempt)
            if fut.done():
                try:
                    return fut.result()
                except OSError as exc:
                    raise ConnectError(exc) from exc
            slice_s = IO_POLL_INTERVAL_S
            if eff_dl is not None:
                rem = eff_dl - self._clock()
                if rem <= 0.0:
                    if abort_bound:
                        if self._guard is not None and (
                            self._guard.is_cancelled or self._guard.remaining() <= 0.0
                        ):
                            self._guard.close_transports()
                            raise RunAborted("timeout")
                        if attempt is not None:
                            attempt.fire("attempt_timeout")
                        raise RunAborted("attempt_timeout")
                    raise ConnectTimeout("DNS resolution timed out")
                slice_s = min(slice_s, rem)
            # Wait briefly on future completion (or wake immediately on guard cancel).
            if self._guard is not None:
                if self._guard.wait_cancel(min(slice_s, 0.02)):
                    with self._fence.lock:
                        self._fence.check_open_locked(attempt)
                    raise RunAborted("cancelled")
            else:
                time.sleep(min(slice_s, 0.02))

    def _connect_address(
        self,
        addrinfo: tuple[Any, ...],
        *,
        eff_dl: float | None,
        abort_bound: bool,
        attempt: Attempt | None,
        local_address: str | None,
        socket_options: Iterable[SOCKET_OPTION],
    ) -> WatchdogStream:
        af, socktype, proto, _canon, sockaddr = addrinfo
        # Atomic under Fence.lock: re-check admission -> create & register socket -> non-blocking connect.
        with self._fence.lock:
            self._fence.check_open_locked(attempt)
            if eff_dl is not None and self._clock() >= eff_dl:
                if abort_bound:
                    raise RunAborted("attempt_timeout")
                raise ConnectTimeout()
            sock = socket.socket(af, socktype, proto)
            try:
                sock.setblocking(False)
                for option in socket_options:
                    sock.setsockopt(*option)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if local_address is not None:
                    sock.bind((local_address, 0))
                self._fence.register_locked(sock, attempt)
                err = sock.connect_ex(sockaddr)
            except BaseException:
                self._fence.sockets.discard(sock)
                if attempt is not None:
                    attempt.discard_locked(sock)
                _shutdown_and_close_socket(sock)
                raise

        try:
            if err == 0:
                with self._fence.lock:
                    self._fence.check_open_locked(attempt)
                return WatchdogStream(
                    sock, fence=self._fence, guard=self._guard, clock=self._clock
                )

            if err not in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY):
                raise OSError(err, os.strerror(err))

            # Poll connect completion outside Fence.lock in <= 100 ms slices.
            while True:
                slice_s = IO_POLL_INTERVAL_S
                if eff_dl is not None:
                    rem = eff_dl - self._clock()
                    if rem <= 0.0:
                        if abort_bound:
                            if self._guard is not None and (
                                self._guard.is_cancelled or self._guard.remaining() <= 0.0
                            ):
                                self._guard.close_transports()
                                raise RunAborted("timeout")
                            if attempt is not None:
                                attempt.fire("attempt_timeout")
                            raise RunAborted("attempt_timeout")
                        raise ConnectTimeout()
                    slice_s = min(slice_s, rem)

                try:
                    ready = _select_wait(sock, "write", slice_s)
                except (OSError, ValueError) as exc:
                    with self._fence.lock:
                        self._fence.check_open_locked(attempt)
                    raise OSError(str(exc)) from exc

                with self._fence.lock:
                    self._fence.check_open_locked(attempt)
                    if ready:
                        so_err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        if so_err == 0:
                            return WatchdogStream(
                                sock, fence=self._fence, guard=self._guard, clock=self._clock
                            )
                        raise OSError(so_err, os.strerror(so_err))
        except BaseException:
            with self._fence.lock:
                self._fence.sockets.discard(sock)
                if attempt is not None:
                    attempt.discard_locked(sock)
            _shutdown_and_close_socket(sock)
            raise

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SOCKET_OPTION] | None = None,
    ) -> NetworkStream:
        attempt = get_current_attempt()
        eff_dl, abort_bound = _compute_op_deadline(timeout, attempt, self._guard, self._clock)
        with self._fence.lock:
            self._fence.check_open_locked(attempt)
        if eff_dl is not None and self._clock() >= eff_dl:
            if abort_bound:
                raise RunAborted("attempt_timeout")
            raise ConnectTimeout()

        opts = list(socket_options) if socket_options is not None else []
        addrinfos = self._resolve_host(host, port, eff_dl, abort_bound, attempt)
        if not addrinfos:
            raise ConnectError(f"getaddrinfo returned no addresses for {host!r}:{port}")

        last_err: OSError | None = None
        for info in addrinfos:
            try:
                return self._connect_address(
                    info,
                    eff_dl=eff_dl,
                    abort_bound=abort_bound,
                    attempt=attempt,
                    local_address=local_address,
                    socket_options=opts,
                )
            except (RunAborted, ConnectTimeout):
                raise
            except OSError as exc:
                last_err = exc
                continue
        raise ConnectError(last_err or f"failed to connect to {host!r}:{port}")

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[SOCKET_OPTION] | None = None,
    ) -> NetworkStream:
        attempt = get_current_attempt()
        with self._fence.lock:
            self._fence.check_open_locked(attempt)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.setblocking(False)
                for option in socket_options or ():
                    sock.setsockopt(*option)
                self._fence.register_locked(sock, attempt)
                sock.connect(path)
            except BaseException:
                self._fence.sockets.discard(sock)
                if attempt is not None:
                    attempt.discard_locked(sock)
                _shutdown_and_close_socket(sock)
                raise
        return WatchdogStream(sock, fence=self._fence, guard=self._guard, clock=self._clock)

    def sleep(self, seconds: float) -> None:
        attempt = get_current_attempt()
        deadline = self._clock() + max(0.0, seconds)
        while True:
            with self._fence.lock:
                self._fence.check_open_locked(attempt)
            rem = deadline - self._clock()
            if rem <= 0.0:
                return
            slice_s = min(rem, IO_POLL_INTERVAL_S)
            if self._guard is not None:
                if self._guard.wait_cancel(slice_s):
                    with self._fence.lock:
                        self._fence.check_open_locked(attempt)
                    raise RunAborted("cancelled")
            else:
                time.sleep(slice_s)


# -------------------------------------------- sealed watchdog connection pool


class SealedPoolRequest(PoolRequest):
    """``PoolRequest`` subclass supporting clean error wakeup without native assertion."""

    def __init__(self, request: httpcore.Request) -> None:
        super().__init__(request)
        self.error: BaseException | None = None

    def fail(self, exc: BaseException) -> None:
        if self.error is None or isinstance(exc, PoolClosed):
            self.error = exc
        self._connection_acquired.set()

    def clear_connection(self) -> None:
        if self.error is not None:
            return
        super().clear_connection()

    def wait_for_connection(
        self, timeout: float | None = None
    ) -> Any:
        if self.error is not None:
            raise self.error
        if self.connection is None:
            self._connection_acquired.wait(timeout=timeout)
        if self.error is not None:
            raise self.error
        if self.connection is None:
            raise PoolTimeout()
        return self.connection


class _AttemptBoundPoolByteStream(PoolByteStream):
    """``PoolByteStream`` subclass that disarms the attempt BEFORE releasing the connection.

    Ensures a completed request's watchdog is disarmed (and its socket registry
    cleared) BEFORE ``HTTP11Connection._response_closed()`` marks the connection
    ``IDLE`` and BEFORE ``_assign_requests_to_connections()`` can hand that socket
    to a sibling request. If the attempt already ``fired``, the connection is
    removed from the pool and closed rather than returned.
    """

    def __init__(
        self,
        *,
        stream: Iterable[bytes],
        pool_request: PoolRequest,
        pool: SealedWatchdogPool,
        attempt: Attempt | None,
    ) -> None:
        super().__init__(stream=stream, pool_request=pool_request, pool=pool)
        self._attempt = attempt
        self._attempt_finalized = False

    def close(self) -> None:
        if not self._attempt_finalized:
            self._attempt_finalized = True
            if self._attempt is not None:
                was_fired = self._attempt.disarm()
                if was_fired and self._pool_request.connection is not None:
                    fired_conn = self._pool_request.connection
                    with self._pool._optional_thread_lock:
                        if fired_conn in self._pool._connections:
                            self._pool._connections.remove(fired_conn)
                    with suppress(Exception):
                        fired_conn.close()
        super().close()


class SealedWatchdogPool(httpcore.ConnectionPool):
    """Sealable, cancellable ``httpcore.ConnectionPool`` subclass (httpcore 1.0.9, D8)."""

    def __init__(
        self,
        *,
        fence: Fence,
        guard: RunGuard | None = None,
        network_backend: WatchdogBackend | None = None,
        max_connections: int | None = DEFAULT_SCAN_MAX_CONNECTIONS,
        max_keepalive_connections: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        **kwargs: Any,
    ) -> None:
        self._fence = fence
        self._guard = guard
        self._clock = clock
        self._closed = False
        backend = network_backend or WatchdogBackend(
            fence=fence, guard=guard, clock=clock
        )
        super().__init__(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            network_backend=backend,
            **kwargs,
        )

    @property
    def is_sealed(self) -> bool:
        return self._closed

    @property
    def fence(self) -> Fence:
        return self._fence

    def _assign_requests_to_connections(self) -> list[Any]:
        if self._closed:
            for req in list(self._requests):
                if req.is_queued():
                    if isinstance(req, SealedPoolRequest):
                        req.fail(PoolClosed("pool_closed"))
                    self._requests.remove(req)
            return []
        return super()._assign_requests_to_connections()

    def handle_request(self, request: httpcore.Request) -> httpcore.Response:
        scheme = request.url.scheme.decode()
        if scheme == "":
            raise UnsupportedProtocol(
                "Request URL is missing an 'http://' or 'https://' protocol."
            )
        if scheme not in ("http", "https", "ws", "wss"):
            raise UnsupportedProtocol(
                f"Request URL has an unsupported protocol '{scheme}://'."
            )

        orig_timeouts = dict(request.extensions.get("timeout", {}))
        pool_request = SealedPoolRequest(request)

        with self._optional_thread_lock:
            if self._closed:
                raise PoolClosed("pool_closed")
            self._requests.append(pool_request)

        try:
            while True:
                attempt = get_current_attempt()
                rem: float | None = None
                if attempt is not None:
                    rem = attempt.remaining()
                elif self._guard is not None:
                    rem = self._guard.remaining()

                if rem is not None and rem <= 0.0:
                    if self._guard is not None and (
                        self._guard.is_cancelled or self._guard.remaining() <= 0.0
                    ):
                        self.close()
                        raise RunAborted("timeout")
                    raise RunAborted("attempt_timeout")

                per_call_pool = orig_timeouts.get("pool", None)
                if per_call_pool is not None and rem is not None:
                    wait_timeout: float | None = min(float(per_call_pool), rem)
                elif rem is not None:
                    wait_timeout = rem
                else:
                    wait_timeout = per_call_pool

                # Recompute and write back absolute remaining timeout for every iteration.
                updated_timeouts: dict[str, Any] = dict(orig_timeouts)
                if rem is not None:
                    for key in ("connect", "read", "write", "pool"):
                        orig_val = orig_timeouts.get(key)
                        updated_timeouts[key] = (
                            min(float(orig_val), rem) if orig_val is not None else rem
                        )
                pool_request.request.extensions["timeout"] = updated_timeouts

                with self._optional_thread_lock:
                    if self._closed:
                        raise PoolClosed("pool_closed")
                    closing = self._assign_requests_to_connections()
                self._close_connections(closing)

                # Re-check guard/attempt and recompute checkout timeout immediately
                # before waiting so expiry between calculation and checkout never
                # sleeps on a stale relative timeout.
                rem_wait: float | None = None
                if attempt is not None:
                    if attempt.is_fired:
                        if self._guard is not None and (
                            self._guard.is_cancelled or self._guard.remaining() <= 0.0
                        ):
                            self.close()
                            raise PoolClosed("pool_closed")
                        raise RunAborted(attempt.fire_reason or "attempt_timeout")
                    rem_wait = attempt.remaining()
                elif self._guard is not None:
                    rem_wait = self._guard.remaining()

                if rem_wait is not None and rem_wait <= 0.0:
                    if self._guard is not None and (
                        self._guard.is_cancelled or self._guard.remaining() <= 0.0
                    ):
                        self.close()
                        raise PoolClosed("pool_closed")
                    raise RunAborted("attempt_timeout")

                if per_call_pool is not None and rem_wait is not None:
                    wait_timeout = min(float(per_call_pool), rem_wait)
                elif rem_wait is not None:
                    wait_timeout = rem_wait
                else:
                    wait_timeout = per_call_pool

                if attempt is not None:
                    attempt.register_waiter(pool_request)
                try:
                    connection = pool_request.wait_for_connection(timeout=wait_timeout)
                except PoolTimeout:
                    if self._guard is not None and (
                        self._guard.is_cancelled or self._guard.remaining() <= 0.0
                    ):
                        self.close()
                        raise PoolClosed("pool_closed") from None
                    raise
                finally:
                    if attempt is not None:
                        attempt.unregister_waiter(pool_request)

                with self._optional_thread_lock:
                    if self._closed:
                        raise PoolClosed("pool_closed")

                try:
                    response = connection.handle_request(pool_request.request)
                except ConnectionNotAvailable:
                    with self._optional_thread_lock:
                        if self._closed:
                            raise PoolClosed("pool_closed") from None
                        pool_request.clear_connection()
                else:
                    break
        except BaseException as exc:
            fired_conn = None
            attempt = get_current_attempt()
            with self._optional_thread_lock:
                if pool_request in self._requests:
                    self._requests.remove(pool_request)
                if (
                    attempt is not None
                    and attempt.is_fired
                    and pool_request.connection is not None
                ):
                    fired_conn = pool_request.connection
                    if fired_conn in self._connections:
                        self._connections.remove(fired_conn)
                closing = self._assign_requests_to_connections()
            if fired_conn is not None:
                with suppress(Exception):
                    fired_conn.close()
            self._close_connections(closing)
            raise exc from None

        assert isinstance(response.stream, Iterable)
        return httpcore.Response(
            status=response.status,
            headers=response.headers,
            content=_AttemptBoundPoolByteStream(
                stream=response.stream,
                pool_request=pool_request,
                pool=self,
                attempt=get_current_attempt(),
            ),
            extensions=response.extensions,
        )

    def close(self) -> None:
        with self._optional_thread_lock:
            self._closed = True
            for req in list(self._requests):
                if req.is_queued():
                    if isinstance(req, SealedPoolRequest):
                        req.fail(PoolClosed("pool_closed"))
                    self._requests.remove(req)
            closing_connections = list(self._connections)
            self._connections = []
        # Release pool lock BEFORE sealing Fence & closing connections.
        self._fence.seal_and_drain()
        self._close_connections(closing_connections)


# --------------------------------------------------------------- run guard


class RunGuard:
    """Per-attempt execution guard combining run deadline, committed lease & cancellation (D8)."""

    def __init__(
        self,
        run_deadline_at: datetime | float,
        *,
        lease_until: datetime | None = None,
        lease_margin_s: float = LEASE_SAFETY_MARGIN_S,
        wall_clock: Callable[[], datetime] = _default_wall_clock,
        mono_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._wall_clock = wall_clock
        self._mono_clock = mono_clock
        self._lease_margin_s = float(lease_margin_s)
        self._cancelled = False
        self._cancel_reason: str | None = None
        self._cancel_event = threading.Event()
        self._active_attempts: set[Attempt] = set()
        self._pools: list[SealedWatchdogPool] = []
        self._run_timer: threading.Timer | None = None

        if isinstance(run_deadline_at, datetime):
            self._deadline_wall: datetime | None = _to_naive_utc(run_deadline_at)
            self._deadline_mono: float | None = None
        else:
            self._deadline_wall = None
            self._deadline_mono = float(run_deadline_at)

        self._lease_valid_until: datetime | None = None
        if lease_until is not None:
            self.on_lease_committed(lease_until)

    @property
    def is_cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    @property
    def lease_valid_until(self) -> datetime | None:
        with self._lock:
            return self._lease_valid_until

    def _schedule_run_timer_locked(self) -> None:
        if self._run_timer is not None:
            self._run_timer.cancel()
            self._run_timer = None
        if self._cancelled or not self._pools:
            return
        rem = self._remaining_locked()
        if rem <= 0.0:
            return
        timer = threading.Timer(rem, self._on_run_deadline_timer)
        timer.daemon = True
        self._run_timer = timer
        timer.start()

    def _on_run_deadline_timer(self) -> None:
        if self.remaining() <= 0.0:
            self.close_transports()

    def _remaining_locked(self) -> float:
        if self._cancelled:
            return 0.0
        candidates: list[float] = []
        if self._deadline_mono is not None:
            candidates.append(self._deadline_mono - self._mono_clock())
        if self._deadline_wall is not None or self._lease_valid_until is not None:
            now_wall = _to_naive_utc(self._wall_clock())
            if self._deadline_wall is not None:
                candidates.append((self._deadline_wall - now_wall).total_seconds())
            if self._lease_valid_until is not None:
                candidates.append((self._lease_valid_until - now_wall).total_seconds())
        if not candidates:
            return 0.0
        return max(0.0, min(candidates))

    def on_lease_committed(self, lease_until: datetime) -> datetime:
        """Record committed DB ``lease_until`` -> local validity ``lease_until - 15 s`` (D8)."""
        valid_until = _to_naive_utc(lease_until) - timedelta(seconds=self._lease_margin_s)
        expired_now = False
        with self._lock:
            self._lease_valid_until = valid_until
            if self._remaining_locked() <= 0.0:
                expired_now = True
            else:
                self._schedule_run_timer_locked()
        if expired_now:
            self.close_transports()
        return valid_until

    def remaining(self) -> float:
        with self._lock:
            return self._remaining_locked()

    def check(self) -> None:
        """Raise :class:`RunAborted` if cancelled, past ``run_deadline_at``, or past local lease."""
        reason: str | None = None
        with self._lock:
            if self._cancelled:
                reason = self._cancel_reason or "cancelled"
            else:
                now_wall = (
                    _to_naive_utc(self._wall_clock())
                    if (self._deadline_wall is not None or self._lease_valid_until is not None)
                    else None
                )
                if (
                    self._lease_valid_until is not None
                    and now_wall is not None
                    and now_wall >= self._lease_valid_until
                ):
                    reason = "lost_lease"
                elif (
                    self._deadline_wall is not None
                    and now_wall is not None
                    and now_wall >= self._deadline_wall
                ) or (
                    self._deadline_mono is not None
                    and self._mono_clock() >= self._deadline_mono
                ):
                    reason = "timeout"
        if reason is not None:
            self.close_transports()
            raise RunAborted(reason)

    def wait_cancel(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds, returning ``True`` immediately if cancelled."""
        return self._cancel_event.wait(timeout=max(0.0, timeout))

    def cancel(self, reason: str = "cancelled") -> None:
        """Run-level cancel: mark cancelled, fire all active attempts, and seal all run pools."""
        with self._lock:
            self._cancelled = True
            if self._cancel_reason is None:
                self._cancel_reason = reason
            self._cancel_event.set()
            timer = self._run_timer
            self._run_timer = None
            attempts = list(self._active_attempts)
            pools = list(self._pools)
        if timer is not None:
            timer.cancel()
        for att in attempts:
            att.fire(reason)
        for pool in pools:
            pool.close()

    def close_transports(self) -> None:
        """Run-level transport close: fire active attempts and seal all run pools."""
        with self._lock:
            timer = self._run_timer
            self._run_timer = None
            attempts = list(self._active_attempts)
            pools = list(self._pools)
        if timer is not None:
            timer.cancel()
        for att in attempts:
            att.fire("timeout")
        for pool in pools:
            pool.close()

    def close(self) -> None:
        """End-of-attempt teardown: stop timers and close all exclusive run transports."""
        self.close_transports()

    def open_run_transport(
        self,
        *,
        max_connections: int = DEFAULT_SCAN_MAX_CONNECTIONS,
        max_keepalive_connections: int | None = None,
        dns_resolver: BoundedDnsResolver | None = None,
        verify: bool | ssl.SSLContext = True,
        **pool_kwargs: Any,
    ) -> httpx.HTTPTransport:
        """Create an exclusive ``httpx.HTTPTransport`` backed by :class:`SealedWatchdogPool`."""
        self.check()
        fence = Fence(lock=self._lock)
        backend = WatchdogBackend(
            fence=fence,
            guard=self,
            dns_resolver=dns_resolver,
            clock=self._mono_clock,
        )
        transport = httpx.HTTPTransport(verify=verify)
        ssl_context = getattr(transport._pool, "_ssl_context", None)
        with suppress(Exception):
            transport._pool.close()
        pool = SealedWatchdogPool(
            fence=fence,
            guard=self,
            network_backend=backend,
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            ssl_context=ssl_context,
            clock=self._mono_clock,
            **pool_kwargs,
        )
        transport._pool = pool
        with self._lock:
            if self._cancelled or self._remaining_locked() <= 0.0:
                should_close = True
            else:
                self._pools.append(pool)
                self._schedule_run_timer_locked()
                should_close = False
        if should_close:
            pool.close()
            self.check()
        return transport

    def begin_attempt(self, *, timeout_s: float = DEFAULT_ATTEMPT_TIMEOUT_S) -> Attempt:
        """Start a single HTTP attempt with ``attempt_deadline = min(guard, now + timeout_s)``."""
        self.check()
        run_rem = self.remaining()
        if run_rem <= 0.0:
            self.check()
        run_level_bound = run_rem <= timeout_s
        attempt_deadline = self._mono_clock() + min(run_rem, timeout_s)
        attempt = Attempt(
            self,
            attempt_deadline,
            run_level_bound=run_level_bound,
            lock=self._lock,
            clock=self._mono_clock,
        )
        with self._lock:
            if self._cancelled:
                should_fire = True
            else:
                self._active_attempts.add(attempt)
                should_fire = False
        if should_fire:
            attempt.fire(self._cancel_reason or "cancelled")
            self.check()
        return attempt
