"""Focused unit & integration tests for Batch 4 (Tasks 3.2–3.5).

Covers:
- Task 3.2: ``MarketDataProvider(allow_fallback=False, admit_at_transport=True)``
- Task 3.3: ``SharedSlidingWindowRateLimiter`` additive ``klass`` migration,
  ``run_budgets``, ``register_budget``/``upgrade_budget``, ``acquire_scoped``
  foreground reserve & cancellation/busy-timeout bounds, ``ScopedLimiter``
- Task 3.4: ``RunGuard``, ``Attempt``, ``Fence``, ``SealedWatchdogPool``,
  ``SealedPoolRequest``, ``WatchdogBackend``, ``WatchdogStream``, ``BoundedDnsResolver``
- Task 3.5: ``tickflow_admission`` scan-scope routing via exclusive transport,
  ``is_installed()`` / ``check_httpcore_hooks()`` fail-closed checks,
  ``Accept-Encoding: identity``, and 8 MiB raw / 32 MiB decompressed bounds
"""

from __future__ import annotations

import gzip
import http.server
import socket
import socketserver
import sqlite3
import ssl
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpcore
import httpx
import pandas as pd
import pytest

from app.core import tickflow_admission
from app.core.rate_limit import (
    BACKGROUND_SCAN_CLASS,
    FOREGROUND_CLASS,
    AdmissionBudgetExceeded,
    BudgetAlreadyUpgradedError,
    RateLimiterRegistry,
    RateLimitUnavailable,
    ScopedLimiter,
    SharedSlidingWindowRateLimiter,
    bootstrap_budget,
    scan_budget_addition,
)
from app.services.indicators_run_guard import (
    BoundedDnsResolver,
    Fence,
    PoolClosed,
    ResponseTooLarge,
    RunAborted,
    RunGuard,
    SealedWatchdogPool,
    WatchdogBackend,
    WatchdogStream,
)
from app.services.screening import provider as provider_mod
from app.services.screening.provider import MarketDataProvider

# ===================================================================== Task 3.2


def _make_kline_df(n: int = 5) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "datetime": pd.date_range("2026-04-01", periods=n, freq="D"),
            "open": [10.0] * n,
            "high": [11.0] * n,
            "low": [9.5] * n,
            "close": [10.5] * n,
            "volume": [1000.0] * n,
            "amount": [10500.0] * n,
        }
    )


def test_provider_allow_fallback_false_skips_tdx(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str | None, list[str]]] = []

    def fake_batch_klines(codes: list[str], **kwargs: Any) -> dict[str, pd.DataFrame]:
        src = kwargs.get("source")
        calls.append((src, list(codes)))
        if src == "tdx":
            return {c: _make_kline_df() for c in codes}
        return {}

    monkeypatch.setattr(provider_mod, "batch_klines", fake_batch_klines)
    empty_reg = RateLimiterRegistry()

    no_fb = MarketDataProvider(
        source="tickflow",
        allow_fallback=False,
        chunk_size=10,
        rate_limiters=empty_reg,
    )
    data_no_fb, skipped_no_fb = no_fb.fetch(
        ["600519.SH"], min_bars=5, markets={"600519.SH": "cn_stock"}
    )
    assert data_no_fb == {}
    assert skipped_no_fb == ["600519.SH"]
    assert calls == [("tickflow", ["600519.SH"])]

    calls.clear()
    with_fb = MarketDataProvider(
        source="tickflow",
        allow_fallback=True,
        chunk_size=10,
        rate_limiters=empty_reg,
    )
    data_fb, skipped_fb = with_fb.fetch(
        ["600519.SH"], min_bars=5, markets={"600519.SH": "cn_stock"}
    )
    assert "600519.SH" in data_fb and skipped_fb == []
    assert calls == [("tickflow", ["600519.SH"]), ("tdx", ["600519.SH"])]


def test_provider_admit_at_transport_defers_first_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class _CountingLimiter:
        def acquire(self) -> None:
            events.append("acquire")

    def fake_batch_klines(codes: list[str], **kwargs: Any) -> dict[str, pd.DataFrame]:
        scope = tickflow_admission._SCOPE.get()
        assert scope is not None
        events.append(f"before_http:prepaid={scope._prepaid}")
        # Simulate two HTTP attempts (initial + SDK retry) inside the scope.
        scope.admit()
        scope.admit()
        return {c: _make_kline_df() for c in codes}

    def fake_get_kline(code: str, freq: str = "1d", **kwargs: Any) -> pd.DataFrame:
        scope = tickflow_admission._SCOPE.get()
        assert scope is not None
        events.append(f"before_http:prepaid={scope._prepaid}")
        scope.admit()
        scope.admit()
        return _make_kline_df()

    monkeypatch.setattr(provider_mod, "batch_klines", fake_batch_klines)
    monkeypatch.setattr(provider_mod, "get_kline", fake_get_kline)
    reg = RateLimiterRegistry()
    counting = _CountingLimiter()
    reg.register("tickflow", lambda: counting)

    # admit_at_transport=True: NO upfront acquire; both HTTP attempts acquire inside scope.
    prov_transport = MarketDataProvider(
        source="tickflow",
        rate_limiters=reg,
        admit_at_transport=True,
        allow_fallback=False,
    )
    prov_transport.fetch(["600519.SH"], min_bars=5)
    assert events == ["before_http:prepaid=0", "acquire", "acquire"]

    events.clear()
    prov_transport.fetch_one("600519.SH", min_bars=5)
    assert events == ["before_http:prepaid=0", "acquire", "acquire"]

    # Default admit_at_transport=False: 1 upfront acquire, first HTTP attempt prepaid, 2nd acquires.
    events.clear()
    prov_upfront = MarketDataProvider(
        source="tickflow",
        rate_limiters=reg,
        admit_at_transport=False,
        allow_fallback=False,
    )
    prov_upfront.fetch(["600519.SH"], min_bars=5)
    assert events == ["acquire", "before_http:prepaid=1", "acquire"]


# ===================================================================== Task 3.3


def test_rate_limit_additive_klass_migration_on_legacy_db(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_rl.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE admissions (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, ts REAL NOT NULL)"
    )
    conn.execute("INSERT INTO admissions (source, ts) VALUES ('tickflow', 100.0)")
    conn.commit()
    conn.close()

    limiter = SharedSlidingWindowRateLimiter(
        db_path, max_calls=60, window=60.0, _clock=lambda: 105.0
    )
    limiter.register_budget("run-1", 10)

    conn = sqlite3.connect(db_path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(admissions)").fetchall()}
    assert "klass" in cols
    assert "token" in cols
    indexes = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    }
    assert "admissions_token_uq" in indexes
    klass_val = conn.execute("SELECT klass FROM admissions WHERE ts = 100.0").fetchone()[0]
    assert klass_val == FOREGROUND_CLASS
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert "run_budgets" in tables
    conn.close()


def test_rate_limit_foreground_reserve_and_bg_cap(tmp_path: Path) -> None:
    now = [1000.0]
    sleeps: list[float] = []

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    limiter = SharedSlidingWindowRateLimiter(
        tmp_path / "rl.db",
        max_calls=50,
        window=60.0,
        _clock=lambda: now[0],
        _sleep=fake_sleep,
    )
    guard = RunGuard(time.monotonic() + 300.0)
    limiter.register_budget("bg-run", 100)

    # Background cap = max_calls (50) - reserve (40) = 10.
    for _ in range(10):
        limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "bg-run", guard, foreground_reserve=40)
    assert sleeps == []

    # All 40 foreground slots remain immediately available with zero waiting.
    for _ in range(40):
        limiter.acquire()
    assert sleeps == []

    # 11th background call must wait for the window to roll forward (60s).
    limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "bg-run", guard, foreground_reserve=40)
    assert len(sleeps) == 1 and sleeps[0] == pytest.approx(60.0)

    # Verify foreground activity pushes down effective background headroom within total cap.
    now[0] += 100.0
    sleeps.clear()
    for _ in range(45):
        limiter.acquire()
    for _ in range(5):
        limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "bg-run", guard, foreground_reserve=40)
    assert sleeps == []
    limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "bg-run", guard, foreground_reserve=40)
    assert len(sleeps) == 1 and sleeps[0] == pytest.approx(60.0)


def test_rate_limit_bootstrap_and_atomic_upgrade_budget(tmp_path: Path) -> None:
    assert bootstrap_budget(1) == 17
    assert bootstrap_budget(2) == 23
    assert scan_budget_addition(500, 2, chunk_size=50) == 50
    assert scan_budget_addition(0, 2, chunk_size=50) == 5

    now = [2000.0]
    limiter = SharedSlidingWindowRateLimiter(
        tmp_path / "budget.db",
        max_calls=120,
        window=60.0,
        _clock=lambda: now[0],
    )
    guard = RunGuard(time.monotonic() + 30.0)
    limiter.register_budget("run-a", 17)
    scoped = ScopedLimiter(limiter, run_key="run-a", guard=guard)

    for _ in range(5):
        scoped.acquire()
    assert limiter.get_budget("run-a") == (5, 17)

    new_budget = limiter.upgrade_budget("run-a", 10)
    assert new_budget == 15
    assert limiter.get_budget("run-a") == (5, 15)

    for _ in range(10):
        scoped.acquire()
    assert limiter.get_budget("run-a") == (15, 15)

    # Exceeding budget raises AdmissionBudgetExceeded without recording an admission row.
    conn = sqlite3.connect(tmp_path / "budget.db")
    before_rows = conn.execute("SELECT COUNT(*) FROM admissions").fetchone()[0]
    conn.close()

    with pytest.raises(AdmissionBudgetExceeded):
        scoped.acquire()

    conn = sqlite3.connect(tmp_path / "budget.db")
    after_rows = conn.execute("SELECT COUNT(*) FROM admissions").fetchone()[0]
    conn.close()
    assert after_rows == before_rows == 15


def test_rate_limit_acquire_scoped_cancel_and_busy_timeout_bounds(tmp_path: Path) -> None:
    db_path = tmp_path / "cancel_rl.db"
    limiter = SharedSlidingWindowRateLimiter(
        db_path, max_calls=41, window=60.0, busy_timeout=5.0
    )
    limiter.register_budget("run-c", 50)
    guard1 = RunGuard(time.monotonic() + 30.0)
    # Fill the single background slot (41 - 40 = 1).
    limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "run-c", guard1)

    # 2nd call enters 60s quota wait; cancelling guard1 must wake it immediately.
    err: list[BaseException] = []

    def _waiter() -> None:
        try:
            limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "run-c", guard1)
        except BaseException as exc:  # noqa: BLE001
            err.append(exc)

    t = threading.Thread(target=_waiter)
    t0 = time.monotonic()
    t.start()
    time.sleep(0.05)
    guard1.cancel("stop_now")
    t.join(timeout=2.0)
    elapsed = time.monotonic() - t0
    assert not t.is_alive()
    assert elapsed < 0.5
    assert len(err) == 1 and isinstance(err[0], RunAborted)

    # External writer holding BEGIN IMMEDIATE lock: tight guard deadline exits via RunAborted,
    # and cancelling a longer guard also aborts quickly rather than waiting 5s.
    blocker = sqlite3.connect(db_path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        short_guard = RunGuard(time.monotonic() + 0.15)
        t_start = time.monotonic()
        with pytest.raises(RunAborted):
            limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "run-c", short_guard)
        assert time.monotonic() - t_start < 0.6

        long_guard = RunGuard(time.monotonic() + 30.0)
        cancel_err: list[BaseException] = []

        def _locked_waiter() -> None:
            try:
                limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "run-c", long_guard)
            except BaseException as exc:  # noqa: BLE001
                cancel_err.append(exc)

        t2 = threading.Thread(target=_locked_waiter)
        t_start2 = time.monotonic()
        t2.start()
        time.sleep(0.05)
        long_guard.cancel("lock_cancel")
        t2.join(timeout=2.0)
        assert not t2.is_alive()
        assert time.monotonic() - t_start2 < 0.6
        assert len(cancel_err) == 1 and isinstance(cancel_err[0], RunAborted)
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()


# ===================================================================== Task 3.4


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_http_server(
    handler_cls: type[http.server.BaseHTTPRequestHandler],
) -> tuple[_ThreadedHTTPServer, int]:
    srv = _ThreadedHTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, port


def test_run_guard_committed_lease_delay_never_extrapolates() -> None:
    t0 = datetime(2026, 4, 20, 7, 30, 0, tzinfo=UTC).replace(tzinfo=None)
    now = [t0]
    guard = RunGuard(
        t0 + timedelta(seconds=300),
        wall_clock=lambda: now[0],
    )
    # Heartbeat committed lease_until = t0 + 90s, but ack arrived 20s late (at t0 + 20s).
    now[0] = t0 + timedelta(seconds=20)
    valid = guard.on_lease_committed(t0 + timedelta(seconds=90))
    assert valid == t0 + timedelta(seconds=75)
    assert guard.lease_valid_until == t0 + timedelta(seconds=75)

    now[0] = t0 + timedelta(seconds=74)
    guard.check()
    assert guard.remaining() == pytest.approx(1.0)

    now[0] = t0 + timedelta(seconds=75)
    with pytest.raises(RunAborted) as exc_info:
        guard.check()
    assert exc_info.value.reason == "lost_lease"


def test_sealed_pool_close_seals_wakes_waiters_and_blocks_pool_bytestream_callback() -> None:
    entered = threading.Event()
    entered_count = 0
    entered_lock = threading.Lock()
    release_srv = threading.Event()

    class _SlowHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            nonlocal entered_count
            self.send_response(200)
            self.send_header("Content-Length", "10")
            self.end_headers()
            self.wfile.write(b"12345")
            self.wfile.flush()
            with entered_lock:
                entered_count += 1
                if entered_count >= 2:
                    entered.set()
            release_srv.wait(timeout=5.0)
            try:
                self.wfile.write(b"67890")
                self.wfile.flush()
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_SlowHandler)
    guard = RunGuard(time.monotonic() + 30.0)
    transport = guard.open_run_transport(max_connections=2)
    pool: SealedWatchdogPool = transport._pool  # type: ignore[assignment]
    connect_calls_after_seal = 0
    create_calls_after_seal = 0
    orig_connect = pool._network_backend.connect_tcp
    orig_create = pool.create_connection

    def _spy_connect(*args: Any, **kwargs: Any) -> Any:
        nonlocal connect_calls_after_seal
        if pool.is_sealed:
            connect_calls_after_seal += 1
        return orig_connect(*args, **kwargs)

    def _spy_create(*args: Any, **kwargs: Any) -> Any:
        nonlocal create_calls_after_seal
        if pool.is_sealed:
            create_calls_after_seal += 1
        return orig_create(*args, **kwargs)

    pool._network_backend.connect_tcp = _spy_connect  # type: ignore[method-assign]
    pool.create_connection = _spy_create  # type: ignore[method-assign]

    active_resps: list[httpcore.Response] = []
    active_lock = threading.Lock()
    waiter_err: list[BaseException] = []

    def _hold_active() -> None:
        req = httpcore.Request(
            "GET",
            f"http://127.0.0.1:{port}/slow",
            headers=[(b"host", f"127.0.0.1:{port}".encode("ascii"))],
        )
        resp = pool.handle_request(req)
        with active_lock:
            active_resps.append(resp)

    def _queued_waiter() -> None:
        req = httpcore.Request(
            "GET",
            f"http://127.0.0.1:{port}/wait",
            headers=[(b"host", f"127.0.0.1:{port}".encode("ascii"))],
        )
        try:
            pool.handle_request(req)
        except BaseException as exc:  # noqa: BLE001
            waiter_err.append(exc)

    try:
        t1 = threading.Thread(target=_hold_active)
        t2 = threading.Thread(target=_hold_active)
        t1.start()
        t2.start()
        assert entered.wait(timeout=3.0)
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        assert len(active_resps) == 2

        # 3rd request queues in wait_for_connection (max_connections=2 saturated).
        t3 = threading.Thread(target=_queued_waiter)
        t3.start()
        deadline_q = time.monotonic() + 2.0
        while time.monotonic() < deadline_q:
            with pool._optional_thread_lock:
                if any(r.is_queued() for r in pool._requests):
                    break
            time.sleep(0.01)

        # Run-level close seals pool, wakes waiter immediately with PoolClosed (no AssertionError).
        t_close = time.monotonic()
        pool.close()
        t3.join(timeout=2.0)
        assert not t3.is_alive()
        assert time.monotonic() - t_close < 0.5
        assert len(waiter_err) == 1 and isinstance(waiter_err[0], PoolClosed)

        # Any new request after seal fast-fails with PoolClosed and 0 connect_tcp calls.
        with pytest.raises(PoolClosed):
            pool.handle_request(httpcore.Request("GET", f"http://127.0.0.1:{port}/after"))
        assert connect_calls_after_seal == 0

        # Closing active PoolByteStreams triggers PoolByteStream.close() -> _assign_requests_to_connections.
        # Must NOT call create_connection and must leave pool._requests empty.
        for r in active_resps:
            r.close()
        assert create_calls_after_seal == 0
        with pool._optional_thread_lock:
            assert pool._requests == []
    finally:
        release_srv.set()
        guard.close()
        srv.shutdown()
        srv.server_close()


def test_sealed_pool_request_level_timeout_does_not_seal_pool_or_hurt_siblings() -> None:
    both_in = threading.Event()
    in_count = 0
    in_lock = threading.Lock()
    release_srv = threading.Event()

    class _SiblingHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            nonlocal in_count
            with in_lock:
                in_count += 1
                if in_count >= 2:
                    both_in.set()
            release_srv.wait(timeout=5.0)
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_SiblingHandler)
    guard = RunGuard(time.monotonic() + 30.0)
    transport = guard.open_run_transport(max_connections=2)
    pool: SealedWatchdogPool = transport._pool  # type: ignore[assignment]
    sibling_statuses: list[int] = []

    def _sibling() -> None:
        with guard.begin_attempt(timeout_s=10.0):
            resp = transport.handle_request(httpx.Request("GET", f"http://127.0.0.1:{port}/s"))
            try:
                resp.read()
                sibling_statuses.append(resp.status_code)
            finally:
                resp.close()

    try:
        t1 = threading.Thread(target=_sibling)
        t2 = threading.Thread(target=_sibling)
        t1.start()
        t2.start()
        assert both_in.wait(timeout=3.0)

        # 3rd request has short per-call pool timeout -> PoolTimeout ONLY for itself, pool NOT sealed.
        req3 = httpx.Request(
            "GET",
            f"http://127.0.0.1:{port}/w",
            extensions={"timeout": {"connect": 5.0, "read": 5.0, "write": 5.0, "pool": 0.05}},
        )
        with guard.begin_attempt(timeout_s=10.0), pytest.raises(httpx.PoolTimeout):
            transport.handle_request(req3)

        assert not pool.is_sealed
        release_srv.set()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        assert sibling_statuses == [200, 200]
    finally:
        release_srv.set()
        guard.close()
        srv.shutdown()
        srv.server_close()


def test_sealed_pool_connection_not_available_retry_recomputes_timeout() -> None:
    now = [100.0]
    guard = RunGuard(110.0, mono_clock=lambda: now[0])
    fence = Fence(lock=guard._lock)
    pool = SealedWatchdogPool(fence=fence, guard=guard, max_connections=2, clock=lambda: now[0])

    seen_timeouts: list[dict[str, Any]] = []

    class _FlakyConn:
        def __init__(self) -> None:
            self.calls = 0

        def can_handle_request(self, origin: Any) -> bool:
            return True

        def is_available(self) -> bool:
            return True

        def has_expired(self) -> bool:
            return False

        def is_idle(self) -> bool:
            return True

        def is_closed(self) -> bool:
            return False

        def close(self) -> None:
            pass

        def handle_request(self, request: httpcore.Request) -> httpcore.Response:
            self.calls += 1
            seen_timeouts.append(dict(request.extensions.get("timeout", {})))
            if self.calls == 1:
                # Advance clock so only 0.4s remains on attempt before retry.
                now[0] = 109.6
                raise httpcore.ConnectionNotAvailable()
            return httpcore.Response(200, content=b"ok")

    flaky = _FlakyConn()
    pool.create_connection = lambda origin: flaky  # type: ignore[method-assign]

    req = httpcore.Request(
        "GET",
        "http://127.0.0.1/retry",
        extensions={"timeout": {"connect": 10.0, "read": 10.0, "write": 10.0, "pool": 10.0}},
    )
    try:
        with guard.begin_attempt(timeout_s=30.0):
            resp = pool.handle_request(req)
            resp.close()
        assert len(seen_timeouts) == 2
        assert seen_timeouts[0]["read"] == pytest.approx(10.0)
        assert seen_timeouts[1]["read"] == pytest.approx(0.4)
        assert seen_timeouts[1]["pool"] == pytest.approx(0.4)

        # If clock advances past deadline before retry, raises RunAborted instead of retrying.
        now[0] = 105.0
        pool._connections.clear()
        flaky2 = _FlakyConn()

        def _expire_then_cna(request: httpcore.Request) -> httpcore.Response:
            now[0] = 111.0
            raise httpcore.ConnectionNotAvailable()

        flaky2.handle_request = _expire_then_cna  # type: ignore[method-assign]
        pool.create_connection = lambda origin: flaky2  # type: ignore[method-assign]
        with guard.begin_attempt(timeout_s=30.0), pytest.raises(RunAborted):
            pool.handle_request(httpcore.Request("GET", "http://127.0.0.1/expire"))
    finally:
        guard.close()


def test_watchdog_backend_dns_cancel_and_pool_full_immediate_fail() -> None:
    dns_entered = threading.Event()
    dns_release = threading.Event()
    entered_count = 0
    entered_lock = threading.Lock()

    def _blocking_dns(host: str, port: int, type: int = 0) -> list[Any]:
        nonlocal entered_count
        with entered_lock:
            entered_count += 1
            if entered_count >= 2:
                dns_entered.set()
        dns_release.wait(timeout=5.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port))]

    resolver = BoundedDnsResolver(max_workers=2, resolver_fn=_blocking_dns)
    guard = RunGuard(time.monotonic() + 30.0)
    fence = Fence(lock=guard._lock)
    backend = WatchdogBackend(fence=fence, guard=guard, dns_resolver=resolver)
    errs: list[BaseException] = []

    def _do_connect() -> None:
        try:
            with guard.begin_attempt(timeout_s=10.0):
                backend.connect_tcp("example.invalid", 80, timeout=10.0)
        except BaseException as exc:  # noqa: BLE001
            errs.append(exc)

    try:
        t1 = threading.Thread(target=_do_connect)
        t2 = threading.Thread(target=_do_connect)
        t1.start()
        t2.start()
        assert dns_entered.wait(timeout=2.0)

        # 3rd concurrent DNS fails IMMEDIATELY because 2-worker pool is saturated.
        t0 = time.monotonic()
        with pytest.raises(RunAborted) as exc_info, guard.begin_attempt(timeout_s=10.0):
            backend.connect_tcp("example.invalid", 80, timeout=10.0)
        assert exc_info.value.reason == "dns_pool_full"
        assert time.monotonic() - t0 < 0.2

        # Cancelling guard aborts both blocked DNS callers promptly without waiting for DNS release.
        t_cancel = time.monotonic()
        guard.cancel("stop_dns")
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        assert not t1.is_alive() and not t2.is_alive()
        assert time.monotonic() - t_cancel < 0.5
        assert len(errs) == 2 and all(isinstance(e, RunAborted) for e in errs)
    finally:
        dns_release.set()
        resolver.shutdown()
        guard.close()


def test_watchdog_backend_tls_handshake_cancel_and_pre_syscall_fence() -> None:
    # Part A: TLS handshake stall — server accepts TCP and never replies to ClientHello.
    tls_accepted = threading.Event()
    tls_srv_socks: list[socket.socket] = []
    tls_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tls_listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    tls_listener.bind(("127.0.0.1", 0))
    tls_port = tls_listener.getsockname()[1]
    tls_listener.listen(4)

    def _accept_stall() -> None:
        try:
            conn, _ = tls_listener.accept()
            tls_srv_socks.append(conn)
            tls_accepted.set()
            time.sleep(5.0)
        except OSError:
            pass

    acc_t = threading.Thread(target=_accept_stall, daemon=True)
    acc_t.start()

    guard = RunGuard(time.monotonic() + 30.0)
    fence = Fence(lock=guard._lock)
    backend = WatchdogBackend(fence=fence, guard=guard)
    tls_errs: list[BaseException] = []

    def _run_tls() -> None:
        try:
            with guard.begin_attempt(timeout_s=10.0):
                stream = backend.connect_tcp("127.0.0.1", tls_port, timeout=10.0)
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                stream.start_tls(ctx, server_hostname="localhost", timeout=10.0)
        except BaseException as exc:  # noqa: BLE001
            tls_errs.append(exc)

    try:
        t_tls = threading.Thread(target=_run_tls)
        t_tls.start()
        assert tls_accepted.wait(timeout=2.0)
        time.sleep(0.05)
        t0 = time.monotonic()
        fence.seal_and_drain()
        guard.cancel("stop_tls")
        t_tls.join(timeout=2.0)
        assert not t_tls.is_alive()
        assert time.monotonic() - t0 < 0.5
        assert len(tls_errs) == 1 and isinstance(tls_errs[0], RunAborted)
    finally:
        tls_listener.close()
        for s in tls_srv_socks:
            s.close()
        guard.close()

    # Part B: Pre-syscall pause after DNS before connect_ex -> pool close -> 0 TCP connects.
    accepted_count = 0
    zero_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    zero_listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    zero_listener.bind(("127.0.0.1", 0))
    zero_port = zero_listener.getsockname()[1]
    zero_listener.listen(4)
    zero_listener.settimeout(0.2)

    def _watch_accept() -> None:
        nonlocal accepted_count
        try:
            conn, _ = zero_listener.accept()
            accepted_count += 1
            conn.close()
        except OSError:
            pass

    w_t = threading.Thread(target=_watch_accept, daemon=True)
    w_t.start()

    guard2 = RunGuard(time.monotonic() + 30.0)
    fence2 = Fence(lock=guard2._lock)
    backend2 = WatchdogBackend(fence=fence2, guard=guard2)
    orig_resolve = backend2._resolve_host

    def _resolve_then_seal(*args: Any, **kwargs: Any) -> list[Any]:
        res = orig_resolve(*args, **kwargs)
        # Simulate pool.close() sealing Fence AFTER DNS returned and BEFORE connect_ex!
        fence2.seal_and_drain()
        return res

    backend2._resolve_host = _resolve_then_seal  # type: ignore[method-assign]
    try:
        with guard2.begin_attempt(timeout_s=10.0), pytest.raises(PoolClosed):
            backend2.connect_tcp("127.0.0.1", zero_port, timeout=10.0)
        w_t.join(timeout=1.0)
        assert accepted_count == 0
    finally:
        zero_listener.close()
        guard2.close()

    # Part C: Pre-syscall fence on WatchdogStream.write / read -> 0 bytes after seal.
    s_a, s_b = socket.socketpair()
    s_a.setblocking(False)
    s_b.setblocking(False)
    try:
        fence3 = Fence()
        stream3 = WatchdogStream(s_a, fence=fence3)
        fence3.seal_and_drain()
        with pytest.raises(PoolClosed):
            stream3.write(b"must-not-send", timeout=1.0)
        with pytest.raises(PoolClosed):
            stream3.read(16, timeout=1.0)
        with pytest.raises(BlockingIOError):
            s_b.recv(16)
    finally:
        s_a.close()
        s_b.close()


def test_keepalive_reuse_reregisters_socket_and_prior_disarmed_timer_is_harmless() -> None:
    req2_started = threading.Event()
    req2_release = threading.Event()
    client_ports: list[int] = []

    class _KeepAliveHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            client_ports.append(self.client_address[1])
            if self.path == "/fast":
                body = b"fast"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)
            else:
                req2_started.set()
                req2_release.wait(timeout=5.0)
                body = b"slow"
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_KeepAliveHandler)
    guard = RunGuard(time.monotonic() + 30.0)
    transport = guard.open_run_transport(max_connections=1, max_keepalive_connections=1)
    req2_err: list[BaseException] = []

    try:
        # Request 1 has a very short 0.15s attempt timeout; completes quickly & disarms BEFORE return.
        with guard.begin_attempt(timeout_s=0.15) as att1:
            r1 = transport.handle_request(httpx.Request("GET", f"http://127.0.0.1:{port}/fast"))
            try:
                assert r1.read() == b"fast"
                att1.disarm()
            finally:
                r1.close()

        # Request 2 reuses the SAME keepalive socket with a 0.35s attempt timeout.
        def _run_req2() -> None:
            try:
                with guard.begin_attempt(timeout_s=0.35):
                    r2 = transport.handle_request(
                        httpx.Request("GET", f"http://127.0.0.1:{port}/slow")
                    )
                    try:
                        r2.read()
                    finally:
                        r2.close()
            except BaseException as exc:  # noqa: BLE001
                req2_err.append(exc)

        t2 = threading.Thread(target=_run_req2)
        t_start = time.monotonic()
        t2.start()
        assert req2_started.wait(timeout=2.0)

        # Wait past Request 1's 0.15s deadline -> Request 2 must STILL be alive (prior timer disarmed!).
        time.sleep(0.20)
        assert t2.is_alive()

        # Wait for Request 2's own 0.35s watchdog to fire on the reused socket!
        t2.join(timeout=2.0)
        elapsed = time.monotonic() - t_start
        assert not t2.is_alive()
        assert 0.25 <= elapsed < 1.2
        assert len(req2_err) == 1 and isinstance(req2_err[0], RunAborted)
        # Same TCP client port confirms keepalive connection reuse.
        assert len(client_ports) == 2 and client_ports[0] == client_ports[1]
    finally:
        req2_release.set()
        guard.close()
        srv.shutdown()
        srv.server_close()


# ===================================================================== Task 3.5


def test_is_installed_probe_and_httpcore_drift_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert tickflow_admission.install() is True
    assert tickflow_admission.is_installed() is True
    ok, reason = tickflow_admission.check_httpcore_hooks()
    assert ok is True and reason is None

    # Version < 1.0.9 or minor != 0 must fail closed.
    monkeypatch.setattr(httpcore, "__version__", "1.0.8")
    assert tickflow_admission.is_installed() is False
    monkeypatch.setattr(httpcore, "__version__", "1.1.0")
    assert tickflow_admission.is_installed() is False
    monkeypatch.undo()
    assert tickflow_admission.is_installed() is True

    # Missing ConnectionPool private method must fail closed.
    monkeypatch.setattr(httpcore.ConnectionPool, "_assign_requests_to_connections", None)
    assert tickflow_admission.is_installed() is False
    monkeypatch.undo()
    assert tickflow_admission.is_installed() is True

    # PoolByteStream.close drifting away from _assign_requests_to_connections must fail closed.
    from httpcore._sync.connection_pool import PoolByteStream

    monkeypatch.setattr(PoolByteStream, "close", lambda self: None)
    assert tickflow_admission.is_installed() is False
    monkeypatch.undo()
    assert tickflow_admission.is_installed() is True


def test_scan_transport_routing_isolated_from_shared_pool_and_identity_header(
    tmp_path: Path,
) -> None:
    seen_headers: list[str | None] = []

    class _OkHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            seen_headers.append(self.headers.get("Accept-Encoding"))
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_OkHandler)
    shared_hits = 0

    class _SentinelShared(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal shared_hits
            shared_hits += 1
            return httpx.Response(200, content=b'{"source":"shared"}', request=request)

    shared_transport = _SentinelShared()
    shared_client = httpx.Client(transport=shared_transport)
    admitted = tickflow_admission._AdmittedHttp(shared_client)

    rl = SharedSlidingWindowRateLimiter(
        tmp_path / "scan_rl.db", max_calls=120, window=60.0
    )
    rl.register_budget("run-iso", 5)
    guard = RunGuard(time.monotonic() + 30.0)
    exclusive = guard.open_run_transport()
    scoped = ScopedLimiter(rl, run_key="run-iso", guard=guard, transport=exclusive)

    try:
        # Outside scope -> uses shared transport untouched.
        r_fg = admitted.request("GET", f"http://127.0.0.1:{port}/fg")
        assert r_fg.json() == {"source": "shared"}
        assert shared_hits == 1

        # Inside scan scope -> routes through exclusive SealedWatchdogPool, never touches shared pool.
        with tickflow_admission.admission_scope(scoped, prepaid=0):
            r_bg = admitted.request("GET", f"http://127.0.0.1:{port}/bg")
        assert r_bg.status_code == 200
        assert r_bg.json() == {"ok": True}
        assert shared_hits == 1
        assert shared_client._transport is shared_transport
        assert seen_headers == ["identity"]
        assert rl.get_budget("run-iso") == (1, 5)
    finally:
        guard.close()
        shared_client.close()
        srv.shutdown()
        srv.server_close()


def test_post_admission_pre_send_cancel_issues_zero_http() -> None:
    server_hits = 0

    class _CountHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal server_hits
            server_hits += 1
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_CountHandler)
    guard = RunGuard(time.monotonic() + 30.0)
    exclusive = guard.open_run_transport()

    class _CancelDuringAdmit:
        def acquire(self) -> None:
            # Cancel arrives right after admission returns, before HTTP send begins.
            guard.cancel("late_cancel")

    client = httpx.Client()
    admitted = tickflow_admission._AdmittedHttp(client)
    try:
        with (
            tickflow_admission.admission_scope(
                _CancelDuringAdmit(), prepaid=0, guard=guard, transport=exclusive
            ),
            pytest.raises(RunAborted),
        ):
            admitted.request("GET", f"http://127.0.0.1:{port}/zero")
        assert server_hits == 0
    finally:
        guard.close()
        client.close()
        srv.shutdown()
        srv.server_close()


def test_wire_bounds_content_length_chunked_raw_and_gzip_bomb() -> None:
    # Build a small gzip bomb: ~40 KiB compressed expanding to 35 MiB (> 32 MiB limit).
    gzip_bomb = gzip.compress(b"\x00" * (35 * 1024 * 1024), compresslevel=6)
    assert len(gzip_bomb) < tickflow_admission.MAX_RESPONSE_BYTES
    good_gzip = gzip.compress(b'{"gzip":"ok"}')
    body_sent_for_declared_large = False

    class _BoundsHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            nonlocal body_sent_for_declared_large
            if self.path == "/cl-huge":
                # Declare 9 MiB (> 8 MiB) without even sending body; client must reject immediately.
                self.send_response(200)
                self.send_header("Content-Length", str(9 * 1024 * 1024))
                self.end_headers()
                self.wfile.flush()
                time.sleep(0.3)
                try:
                    self.wfile.write(b"x" * 1024)
                    self.wfile.flush()
                    body_sent_for_declared_large = True
                except OSError:
                    pass
            elif self.path == "/chunked-huge":
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                chunk = b"a" * (512 * 1024)
                header = f"{len(chunk):x}\r\n".encode("ascii")
                try:
                    for _ in range(20):  # 10 MiB total (> 8 MiB)
                        self.wfile.write(header + chunk + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except OSError:
                    pass
            elif self.path == "/gzip-bomb":
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gzip_bomb)))
                self.end_headers()
                try:
                    self.wfile.write(gzip_bomb)
                    self.wfile.flush()
                except OSError:
                    pass
            elif self.path == "/gzip-ok":
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(good_gzip)))
                self.end_headers()
                self.wfile.write(good_gzip)
                self.wfile.flush()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_BoundsHandler)

    class _NoopLimiter:
        def acquire(self) -> None:
            pass

    guard = RunGuard(time.monotonic() + 30.0)
    exclusive = guard.open_run_transport()
    client = httpx.Client()
    admitted = tickflow_admission._AdmittedHttp(client)
    try:
        # (a) Oversized Content-Length rejected immediately before reading body.
        t0 = time.monotonic()
        with (
            tickflow_admission.admission_scope(
                _NoopLimiter(), prepaid=0, guard=guard, transport=exclusive
            ),
            pytest.raises(ResponseTooLarge),
        ):
            admitted.request("GET", f"http://127.0.0.1:{port}/cl-huge")
        assert time.monotonic() - t0 < 0.25
        assert not body_sent_for_declared_large

        # (b) Chunked raw stream > 8 MiB aborted mid-stream.
        with (
            tickflow_admission.admission_scope(
                _NoopLimiter(), prepaid=0, guard=guard, transport=exclusive
            ),
            pytest.raises(ResponseTooLarge),
        ):
            admitted.request("GET", f"http://127.0.0.1:{port}/chunked-huge")

        # (c) Gzip bomb (< 8 MiB wire, > 32 MiB decoded) aborted at 32 MiB bound.
        with (
            tickflow_admission.admission_scope(
                _NoopLimiter(), prepaid=0, guard=guard, transport=exclusive
            ),
            pytest.raises(ResponseTooLarge),
        ):
            admitted.request("GET", f"http://127.0.0.1:{port}/gzip-bomb")

        # (d) Normal gzip within bounds decodes cleanly and strips Content-Encoding.
        with tickflow_admission.admission_scope(
            _NoopLimiter(), prepaid=0, guard=guard, transport=exclusive
        ):
            ok_resp = admitted.request("GET", f"http://127.0.0.1:{port}/gzip-ok")
        assert ok_resp.status_code == 200
        assert ok_resp.json() == {"gzip": "ok"}
        assert "content-encoding" not in ok_resp.headers
    finally:
        guard.close()
        client.close()
        srv.shutdown()
        srv.server_close()


def test_slow_streaming_body_aborted_on_run_cancel() -> None:
    chunk_sent = threading.Event()
    release_srv = threading.Event()

    class _SlowBodyHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"first")
            self.wfile.flush()
            chunk_sent.set()
            release_srv.wait(timeout=5.0)
            try:
                self.wfile.write(b"x" * 95)
                self.wfile.flush()
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_SlowBodyHandler)

    class _NoopLimiter:
        def acquire(self) -> None:
            pass

    guard = RunGuard(time.monotonic() + 30.0)
    exclusive = guard.open_run_transport()
    client = httpx.Client()
    admitted = tickflow_admission._AdmittedHttp(client)
    err: list[BaseException] = []

    def _run_req() -> None:
        try:
            with tickflow_admission.admission_scope(
                _NoopLimiter(), prepaid=0, guard=guard, transport=exclusive
            ):
                admitted.request("GET", f"http://127.0.0.1:{port}/slow-body")
        except BaseException as exc:  # noqa: BLE001
            err.append(exc)

    try:
        t = threading.Thread(target=_run_req)
        t.start()
        assert chunk_sent.wait(timeout=2.0)
        time.sleep(0.05)
        t0 = time.monotonic()
        guard.cancel("stop_stream")
        t.join(timeout=2.0)
        assert not t.is_alive()
        assert time.monotonic() - t0 < 0.5
        assert len(err) == 1 and isinstance(err[0], RunAborted)
    finally:
        release_srv.set()
        guard.close()
        client.close()
        srv.shutdown()
        srv.server_close()


def test_provider_propagates_fatal_scan_errors_swallowed_by_core_data(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """core-data's concurrent_fetch catches Exception per chunk; provider must still raise fatal scan errors."""
    rl = SharedSlidingWindowRateLimiter(
        tmp_path / "fatal_rl.db", max_calls=120, window=60.0
    )
    rl.register_budget("run-zero", 0)
    guard = RunGuard(time.monotonic() + 30.0)
    transport = guard.open_run_transport()
    scoped = ScopedLimiter(rl, run_key="run-zero", guard=guard, transport=transport)
    reg = RateLimiterRegistry()
    reg.register("tickflow", lambda: scoped)

    client = httpx.Client()
    admitted = tickflow_admission._AdmittedHttp(client)
    http_attempts = 0

    def fake_batch_klines_swallowing(codes: list[str], **kwargs: Any) -> dict[str, pd.DataFrame]:
        nonlocal http_attempts
        # Simulate core-data's concurrent_fetch catching Exception and retrying once.
        swallowed: list[Exception] = []
        for _ in range(2):
            http_attempts += 1
            try:
                admitted.request("GET", "http://127.0.0.1/never")
            except Exception as exc:  # noqa: BLE001
                swallowed.append(exc)
        return {}

    monkeypatch.setattr(provider_mod, "batch_klines", fake_batch_klines_swallowing)
    prov = MarketDataProvider(
        source="tickflow",
        rate_limiters=reg,
        admit_at_transport=True,
        allow_fallback=False,
    )
    try:
        with pytest.raises(AdmissionBudgetExceeded):
            prov.fetch(["600519.SH"], min_bars=5)
        # Retry short-circuited via scope.fatal_error without a second limiter acquire.
        assert rl.get_budget("run-zero") == (0, 0)
        assert http_attempts == 2
    finally:
        guard.close()
        client.close()


# ============================================ T-118 / T-119 regression tests


def test_watchdog_disarmed_before_iter_raw_eof_releases_keepalive_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-119 High #1: Attempt MUST disarm BEFORE iter_raw() EOF returns the TCP socket to pool."""
    client_ports: list[int] = []
    req_a_eof_released = threading.Event()
    release_req_a_post_eof = threading.Event()
    req_b_done = threading.Event()

    class _KeepAliveReuseHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            client_ports.append(self.client_address[1])
            if self.path == "/a":
                body = b"fast-a"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
            else:
                # Hold response past Request A's 0.15s original attempt deadline.
                time.sleep(0.25)
                body = b"slow-b"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_KeepAliveReuseHandler)
    guard = RunGuard(time.monotonic() + 30.0)
    exclusive = guard.open_run_transport(max_connections=1, max_keepalive_connections=1)
    client = httpx.Client()
    admitted = tickflow_admission._AdmittedHttp(client)

    class _NoopLimiter:
        def acquire(self) -> None:
            pass

    orig_read_bounded = tickflow_admission._read_bounded_response
    att_a_state_after_eof: list[str] = []

    def _pausing_read_bounded(resp: httpx.Response, **kwargs: Any) -> tuple[bytes, bool]:
        out = orig_read_bounded(resp, **kwargs)
        if resp.request.url.path == "/a":
            att = kwargs.get("attempt")
            if att is not None:
                att_a_state_after_eof.append(att.state)
            # iter_raw() ALREADY released the keepalive connection at EOF; pause A
            # while B immediately reuses the exact same TCP socket past A's 0.15s timer!
            req_a_eof_released.set()
            release_req_a_post_eof.wait(timeout=3.0)
        return out

    monkeypatch.setattr(tickflow_admission, "_read_bounded_response", _pausing_read_bounded)
    monkeypatch.setattr(tickflow_admission, "DEFAULT_ATTEMPT_TIMEOUT_S", 0.15)

    res_a: list[httpx.Response] = []
    err_a: list[BaseException] = []
    res_b: list[httpx.Response] = []
    err_b: list[BaseException] = []

    def _run_a() -> None:
        try:
            with tickflow_admission.admission_scope(
                _NoopLimiter(), prepaid=0, guard=guard, transport=exclusive
            ):
                res_a.append(admitted.request("GET", f"http://127.0.0.1:{port}/a"))
        except BaseException as exc:  # noqa: BLE001
            err_a.append(exc)

    def _run_b() -> None:
        try:
            assert req_a_eof_released.wait(timeout=2.0)
            monkeypatch.setattr(tickflow_admission, "DEFAULT_ATTEMPT_TIMEOUT_S", 5.0)
            with tickflow_admission.admission_scope(
                _NoopLimiter(), prepaid=0, guard=guard, transport=exclusive
            ):
                res_b.append(admitted.request("GET", f"http://127.0.0.1:{port}/b"))
        except BaseException as exc:  # noqa: BLE001
            err_b.append(exc)
        finally:
            req_b_done.set()

    try:
        ta = threading.Thread(target=_run_a)
        tb = threading.Thread(target=_run_b)
        ta.start()
        tb.start()
        assert req_b_done.wait(timeout=3.0)
        release_req_a_post_eof.set()
        ta.join(timeout=2.0)
        tb.join(timeout=2.0)

        assert err_a == [] and err_b == []
        assert att_a_state_after_eof == ["disarmed"]
        assert len(res_a) == 1 and res_a[0].content == b"fast-a"
        assert len(res_b) == 1 and res_b[0].content == b"slow-b"
        assert len(client_ports) == 2 and client_ports[0] == client_ports[1]
        assert not exclusive._pool.is_sealed  # type: ignore[union-attr]

        # Companion check: if an attempt ALREADY fired before stream close at EOF,
        # _AttemptBoundPoolByteStream.close() MUST remove & close the connection (never return it).
        pool_obj: SealedWatchdogPool = exclusive._pool  # type: ignore[assignment]
        with guard.begin_attempt(timeout_s=5.0) as fired_att:
            resp_f = exclusive.handle_request(
                httpx.Request("GET", f"http://127.0.0.1:{port}/a")
            )
            fired_att.fire("attempt_timeout")
            resp_f.close()
        with pool_obj._optional_thread_lock:
            assert pool_obj._connections == []
    finally:
        release_req_a_post_eof.set()
        guard.close()
        client.close()
        srv.shutdown()
        srv.server_close()


def test_connect_post_poll_expiry_closes_socket_without_fd_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-119 High #2: expiry after connect poll (and sync connect) closes socket without fd leak."""
    import errno as errno_mod

    import app.services.indicators_run_guard as guard_mod

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.listen(4)
    listener.settimeout(2.0)

    peers: list[socket.socket] = []

    def _accept_loop() -> None:
        for _ in range(2):
            try:
                conn, _ = listener.accept()
                conn.settimeout(1.0)
                peers.append(conn)
            except OSError:
                break

    acc_t = threading.Thread(target=_accept_loop, daemon=True)
    acc_t.start()

    now = [100.0]
    guard = RunGuard(200.0, mono_clock=lambda: now[0])
    fence = Fence(lock=guard._lock)
    backend = WatchdogBackend(fence=fence, guard=guard, clock=lambda: now[0])

    created_socks: list[socket.socket] = []
    real_socket = socket.socket
    orig_select_wait = guard_mod._select_wait

    def _expire_after_poll(sock: socket.socket, want: Any, timeout: float) -> bool:
        ready = orig_select_wait(sock, want, timeout)
        # Advance clock past attempt_deadline AFTER poll, BEFORE post-poll check_open_locked.
        now[0] += 5.0
        return ready

    # Case 1: EINPROGRESS -> _select_wait returns ready=True -> clock expires BEFORE check_open_locked.
    class _EinprogressSock(real_socket):
        def connect_ex(self, addr: Any) -> int:
            rc = super().connect_ex(addr)
            return errno_mod.EINPROGRESS if rc == 0 else rc

    def _make_einprogress_sock(*args: Any, **kwargs: Any) -> socket.socket:
        s = _EinprogressSock(*args, **kwargs)
        if kwargs.get("fileno") is None and len(args) < 4:
            created_socks.append(s)
        return s

    # Case 2: synchronous connect (err == 0) -> clock expires immediately after connect_ex.
    class _SyncExpireSock(real_socket):
        def connect_ex(self, addr: Any) -> int:
            rc = super().connect_ex(addr)
            if rc == 0:
                now[0] += 5.0
            return rc

    def _make_sync_sock(*args: Any, **kwargs: Any) -> socket.socket:
        s = _SyncExpireSock(*args, **kwargs)
        if kwargs.get("fileno") is None and len(args) < 4:
            created_socks.append(s)
        return s

    try:
        monkeypatch.setattr(guard_mod, "_select_wait", _expire_after_poll)
        monkeypatch.setattr(guard_mod.socket, "socket", _make_einprogress_sock)
        with guard.begin_attempt(timeout_s=1.0), pytest.raises(RunAborted):
            backend.connect_tcp("127.0.0.1", port, timeout=5.0)

        monkeypatch.setattr(guard_mod.socket, "socket", _make_sync_sock)
        with guard.begin_attempt(timeout_s=1.0), pytest.raises(RunAborted):
            backend.connect_tcp("127.0.0.1", port, timeout=5.0)

        assert len(created_socks) == 2
        assert all(s.fileno() == -1 for s in created_socks)
        assert len(fence.sockets) == 0
        acc_t.join(timeout=2.0)
        assert len(peers) == 2
        # Both loopback peers MUST observe immediate EOF without waiting for guard.close()!
        assert all(p.recv(16) == b"" for p in peers)
    finally:
        for p in peers:
            p.close()
        listener.close()
        guard.close()


def test_checkout_expiry_before_wait_does_not_sleep_on_stale_timeout() -> None:
    """T-119 High #3: expiry between computing timeout and starting checkout must not sleep 350 ms."""
    entered = threading.Event()
    release_srv = threading.Event()

    class _HoldHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            entered.set()
            release_srv.wait(timeout=5.0)
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_HoldHandler)
    guard = RunGuard(time.monotonic() + 30.0)
    transport = guard.open_run_transport(max_connections=1)
    pool: SealedWatchdogPool = transport._pool  # type: ignore[assignment]
    t1_statuses: list[int] = []

    def _hold_conn() -> None:
        with guard.begin_attempt(timeout_s=10.0):
            r = transport.handle_request(httpx.Request("GET", f"http://127.0.0.1:{port}/hold"))
            try:
                r.read()
                t1_statuses.append(r.status_code)
            finally:
                r.close()

    try:
        t1 = threading.Thread(target=_hold_conn)
        t1.start()
        assert entered.wait(timeout=2.0)

        # Pause Request 2 AFTER _assign_requests_to_connections() (after initial timeout calc)
        # until its 0.25s attempt fires; after resuming, checkout must abort in << 0.25s!
        orig_assign = pool._assign_requests_to_connections
        paused_once = False
        resumed_at: list[float] = []

        def _delay_second_req() -> list[Any]:
            nonlocal paused_once
            out = orig_assign()
            if not paused_once and any(r.is_queued() for r in pool._requests):
                paused_once = True
                time.sleep(0.30)
                resumed_at.append(time.monotonic())
            return out

        pool._assign_requests_to_connections = _delay_second_req  # type: ignore[method-assign]
        req2 = httpx.Request(
            "GET",
            f"http://127.0.0.1:{port}/wait",
            extensions={"timeout": {"connect": 5.0, "read": 5.0, "write": 5.0, "pool": 0.35}},
        )
        with guard.begin_attempt(timeout_s=0.25), pytest.raises(RunAborted):
            transport.handle_request(req2)

        assert len(resumed_at) == 1
        post_resume_elapsed = time.monotonic() - resumed_at[0]
        assert post_resume_elapsed < 0.08
        assert not pool.is_sealed

        release_srv.set()
        t1.join(timeout=3.0)
        assert t1_statuses == [200]
    finally:
        release_srv.set()
        guard.close()
        srv.shutdown()
        srv.server_close()


def test_acquire_scoped_cancel_during_quota_select_rolls_back_with_zero_spend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-119 High #4: cancel inside SQLite quota SELECT must roll back with 0 admissions & used=0."""
    db_path = tmp_path / "trace_rl.db"
    limiter = SharedSlidingWindowRateLimiter(db_path, max_calls=120, window=60.0)
    limiter.register_budget("run-trace", 10)
    guard = RunGuard(time.monotonic() + 30.0)

    orig_connect = limiter._connect

    def _traced_connect(*, timeout: float | None = None) -> sqlite3.Connection:
        conn = orig_connect(timeout=timeout)

        def _on_sql(sql: str) -> None:
            if "SELECT COUNT(*), MIN(ts) FROM admissions" in sql:
                guard.cancel("cancelled_in_select")

        conn.set_trace_callback(_on_sql)
        return conn

    monkeypatch.setattr(limiter, "_connect", _traced_connect)

    with pytest.raises(RunAborted) as exc_info:
        limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "run-trace", guard)
    assert exc_info.value.reason == "cancelled_in_select"

    conn = sqlite3.connect(db_path)
    adm_count = conn.execute("SELECT COUNT(*) FROM admissions").fetchone()[0]
    conn.close()
    assert adm_count == 0
    assert limiter.get_budget("run-trace") == (0, 10)


def test_provider_response_too_large_is_chunk_local_sibling_chunk_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T-118 Major #1: ResponseTooLarge affects only its chunk ({}); sibling chunks still succeed."""

    class _ChunkServer(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            if self.path == "/big":
                self.send_response(200)
                self.send_header("Content-Length", str(9 * 1024 * 1024))
                self.end_headers()
                self.wfile.flush()
            else:
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_ChunkServer)
    rl = SharedSlidingWindowRateLimiter(tmp_path / "chunk_rl.db", max_calls=120, window=60.0)
    rl.register_budget("run-chunks", 20)
    guard = RunGuard(time.monotonic() + 30.0)
    exclusive = guard.open_run_transport()
    scoped = ScopedLimiter(rl, run_key="run-chunks", guard=guard, transport=exclusive)
    reg = RateLimiterRegistry()
    reg.register("tickflow", lambda: scoped)

    client = httpx.Client()
    admitted = tickflow_admission._AdmittedHttp(client)

    def _fake_batch_klines_swallowed(codes: list[str], **kwargs: Any) -> dict[str, pd.DataFrame]:
        path = "/big" if codes == ["000001.SZ"] else "/ok"
        try:
            resp = admitted.request("GET", f"http://127.0.0.1:{port}{path}")
            assert resp.status_code == 200
            return {c: _make_kline_df() for c in codes}
        except ResponseTooLarge:
            return {}

    def _fake_batch_klines_direct(codes: list[str], **kwargs: Any) -> dict[str, pd.DataFrame]:
        path = "/big" if codes == ["000001.SZ"] else "/ok"
        resp = admitted.request("GET", f"http://127.0.0.1:{port}{path}")
        assert resp.status_code == 200
        return {c: _make_kline_df() for c in codes}

    prov = MarketDataProvider(
        source="tickflow",
        chunk_size=1,
        max_workers=2,
        rate_limiters=reg,
        admit_at_transport=True,
        allow_fallback=False,
        strict_rate_limit=True,
    )
    try:
        # Both core-data-swallowed and direct-raising ResponseTooLarge stay chunk-local.
        for fn in (_fake_batch_klines_swallowed, _fake_batch_klines_direct):
            monkeypatch.setattr(provider_mod, "batch_klines", fn)
            data, skipped = prov.fetch(["000001.SZ", "600519.SH"], min_bars=5)
            assert "600519.SH" in data
            assert "000001.SZ" not in data
            assert skipped == ["000001.SZ"]
    finally:
        guard.close()
        client.close()
        srv.shutdown()
        srv.server_close()


def test_upgrade_budget_enforces_once_only_and_migrates_legacy_run_budgets(
    tmp_path: Path,
) -> None:
    """T-118 Minor #3: upgrade_budget must be once-only (even after additive migration)."""
    db_path = tmp_path / "legacy_rb.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE admissions (source TEXT NOT NULL, ts REAL NOT NULL, klass TEXT NOT NULL DEFAULT 'foreground')"
    )
    conn.execute(
        "CREATE TABLE run_budgets (run_key TEXT PRIMARY KEY, budget INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL)"
    )
    conn.execute(
        "INSERT INTO run_budgets (run_key, budget, used, updated_at) VALUES ('run-once', 17, 4, 100.0)"
    )
    conn.commit()
    conn.close()

    limiter = SharedSlidingWindowRateLimiter(db_path, max_calls=120, window=60.0)
    upgraded = limiter.upgrade_budget("run-once", 20)
    assert upgraded == 24
    assert limiter.get_budget("run-once") == (4, 24)

    with pytest.raises(BudgetAlreadyUpgradedError, match="already upgraded"):
        limiter.upgrade_budget("run-once", 50)
    assert limiter.get_budget("run-once") == (4, 24)


def test_acquire_scoped_rem_le_zero_raises_run_aborted(tmp_path: Path) -> None:
    """T-118 Minor #2: rem <= 0 must raise RunAborted (never plain RuntimeError)."""
    limiter = SharedSlidingWindowRateLimiter(
        tmp_path / "rem_rl.db", max_calls=120, window=60.0
    )
    limiter.register_budget("run-rem", 10)

    class _ZeroRemGuard:
        def check(self) -> None:
            pass

        def remaining(self) -> float:
            return 0.0

    with pytest.raises(RunAborted):
        limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "run-rem", _ZeroRemGuard())


# ============================================== T-122 / T-121 regression tests


def test_https_expiry_between_tcp_connect_and_start_tls_closes_socket() -> None:
    """T-122 High: HTTPS expiry or cancel between TCP connect and start_tls() must not leak FD."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.listen(4)
    listener.settimeout(2.0)

    peers: list[socket.socket] = []

    def _accept_two() -> None:
        for _ in range(2):
            try:
                conn, _ = listener.accept()
                conn.settimeout(1.0)
                peers.append(conn)
            except OSError:
                break

    acc_t = threading.Thread(target=_accept_two, daemon=True)
    acc_t.start()

    # Case A: attempt deadline expires between connect_tcp() return and start_tls() entry
    # through a real SealedWatchdogPool HTTPS request (hits initial eff_dl check).
    now_a = [100.0]
    guard_a = RunGuard(200.0, mono_clock=lambda: now_a[0])
    transport_a = guard_a.open_run_transport(max_connections=1, verify=False)
    pool_a: SealedWatchdogPool = transport_a._pool  # type: ignore[assignment]
    backend_a = pool_a._network_backend
    orig_connect_a = backend_a.connect_tcp
    captured_a: list[socket.socket] = []

    def _connect_then_expire(*args: Any, **kwargs: Any) -> Any:
        stream = orig_connect_a(*args, **kwargs)
        captured_a.append(stream.get_extra_info("socket"))
        # Advance clock past attempt_deadline (101.0) right before httpcore calls start_tls().
        now_a[0] = 105.0
        return stream

    backend_a.connect_tcp = _connect_then_expire  # type: ignore[method-assign]

    # Case B: guard cancelled (pre-wrap fence check) between connect_tcp() and start_tls().
    guard_b = RunGuard(time.monotonic() + 30.0)
    transport_b = guard_b.open_run_transport(max_connections=1, verify=False)
    pool_b: SealedWatchdogPool = transport_b._pool  # type: ignore[assignment]
    backend_b = pool_b._network_backend
    orig_connect_b = backend_b.connect_tcp
    captured_b: list[socket.socket] = []

    def _connect_then_cancel(*args: Any, **kwargs: Any) -> Any:
        stream = orig_connect_b(*args, **kwargs)
        captured_b.append(stream.get_extra_info("socket"))
        # Mark cancelled directly without sealing sockets first so pre-wrap check runs on live fd.
        with guard_b._lock:
            guard_b._cancelled = True
            guard_b._cancel_reason = "cancel_before_tls"
        return stream

    backend_b.connect_tcp = _connect_then_cancel  # type: ignore[method-assign]

    try:
        with guard_a.begin_attempt(timeout_s=1.0), pytest.raises(RunAborted):
            transport_a.handle_request(
                httpx.Request("GET", f"https://127.0.0.1:{port}/tls-expire")
            )
        assert len(captured_a) == 1
        assert captured_a[0].fileno() == -1
        assert len(pool_a.fence.sockets) == 0

        with guard_b.begin_attempt(timeout_s=5.0), pytest.raises(RunAborted):
            transport_b.handle_request(
                httpx.Request("GET", f"https://127.0.0.1:{port}/tls-cancel")
            )
        assert len(captured_b) == 1
        assert captured_b[0].fileno() == -1
        assert len(pool_b.fence.sockets) == 0

        # Both TCP peers MUST see immediate EOF BEFORE guard_a/guard_b teardown!
        acc_t.join(timeout=2.0)
        assert len(peers) == 2
        assert all(p.recv(16) == b"" for p in peers)
    finally:
        for p in peers:
            p.close()
        listener.close()
        guard_a.close()
        guard_b.close()


def test_acquire_scoped_cancel_during_native_commit_interrupts_with_zero_spend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-122 COMMIT fence: cancel inside native SQLite COMMIT trace must abort with 0 spend."""
    db_path = tmp_path / "commit_fence_rl.db"
    limiter = SharedSlidingWindowRateLimiter(db_path, max_calls=120, window=60.0)
    limiter.register_budget("run-commit-fence", 10)
    guard = RunGuard(time.monotonic() + 30.0)

    orig_connect = limiter._connect
    commit_trace_seen = 0

    def _traced_connect(*, timeout: float | None = None) -> sqlite3.Connection:
        conn = orig_connect(timeout=timeout)

        def _on_sql(sql: str) -> None:
            nonlocal commit_trace_seen
            if sql.strip().upper() == "COMMIT":
                commit_trace_seen += 1
                guard.cancel("cancelled_in_commit")

        conn.set_trace_callback(_on_sql)
        return conn

    monkeypatch.setattr(limiter, "_connect", _traced_connect)

    with pytest.raises(RunAborted) as exc_info:
        limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "run-commit-fence", guard)
    assert exc_info.value.reason == "cancelled_in_commit"
    assert commit_trace_seen == 1

    conn = sqlite3.connect(db_path)
    adm_count = conn.execute("SELECT COUNT(*) FROM admissions").fetchone()[0]
    conn.close()
    assert adm_count == 0
    assert limiter.get_budget("run-commit-fence") == (0, 10)


def test_acquire_scoped_post_autocommit_cancel_and_expiry_do_not_misreport_spend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-124 High: cancel/expiry at post-OP_AutoCommit progress tick must not raise RunAborted.

    Once OP_AutoCommit flips conn.in_transaction to False, the admission is already durable;
    acquire_scoped() returns cleanly (1 admission, used=1), and _AdmittedHttp's subsequent
    post-admission guard.check() still blocks HTTP (0 requests sent).
    """
    db_path = tmp_path / "post_commit_rl.db"
    limiter = SharedSlidingWindowRateLimiter(db_path, max_calls=120, window=60.0)
    limiter.register_budget("run-post-cancel", 10)
    limiter.register_budget("run-post-expire", 10)
    limiter.register_budget("run-post-interrupt", 10)

    def _connect_with_post_commit_hook(
        on_post_commit: Any, *, force_interrupt: bool = False
    ) -> Any:
        def _hooked_connect(*, timeout: float | None = None) -> sqlite3.Connection:
            eff = limiter._busy_timeout if timeout is None else max(0.001, min(limiter._busy_timeout, timeout))

            class _HookConn(sqlite3.Connection):
                def __init__(self, *args: Any, **kwargs: Any) -> None:
                    super().__init__(*args, **kwargs)
                    self.in_commit = False
                    self.post_commit_ticks = 0

                def set_progress_handler(self, handler: Any, n: int) -> None:  # type: ignore[override]
                    if handler is None or n == 0:
                        super().set_progress_handler(None, 0)
                        return

                    def _wrapped() -> int:
                        if self.in_commit and not self.in_transaction:
                            self.post_commit_ticks += 1
                            on_post_commit()
                            if force_interrupt:
                                return 1
                        return int(handler())

                    super().set_progress_handler(_wrapped, n)

                def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
                    is_commit = sql.strip().upper() == "COMMIT"
                    if is_commit:
                        self.in_commit = True
                    try:
                        return super().execute(sql, *args, **kwargs)
                    finally:
                        if is_commit:
                            self.in_commit = False

            conn = sqlite3.connect(
                db_path, timeout=eff, isolation_level=None, factory=_HookConn
            )
            conn.execute(f"PRAGMA busy_timeout = {max(0, int(eff * 1000))}")
            return conn

        return _hooked_connect

    # Case 1: cancellation at the post-OP_AutoCommit COMMIT progress tick (in_transaction=False).
    # acquire_scoped() returns cleanly (1 admission, used=1), and _AdmittedHttp's post-admission
    # guard.check() still blocks the HTTP send (0 requests).
    server_hits = 0

    class _ZeroHttpHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal server_hits
            server_hits += 1
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_ZeroHttpHandler)
    guard_cancel = RunGuard(time.monotonic() + 30.0)
    exclusive = guard_cancel.open_run_transport()
    client = httpx.Client()
    admitted = tickflow_admission._AdmittedHttp(client)
    scoped_cancel = ScopedLimiter(
        limiter, run_key="run-post-cancel", guard=guard_cancel, transport=exclusive
    )

    try:
        post_cancel_fired = [0]

        def _trigger_cancel() -> None:
            post_cancel_fired[0] += 1
            guard_cancel.cancel("post_commit_cancel")

        monkeypatch.setattr(limiter, "_connect", _connect_with_post_commit_hook(_trigger_cancel))

        acquire_returned = 0
        orig_acquire = scoped_cancel.acquire

        def _spy_acquire() -> None:
            nonlocal acquire_returned
            orig_acquire()
            acquire_returned += 1

        scoped_cancel.acquire = _spy_acquire  # type: ignore[method-assign]

        # acquire_scoped() itself returns cleanly (acquire_returned == 1, durable spend),
        # and _AdmittedHttp's subsequent post-admission guard.check() still blocks HTTP.
        with (
            tickflow_admission.admission_scope(scoped_cancel, prepaid=0),
            pytest.raises(RunAborted) as exc_info,
        ):
            admitted.request("GET", f"http://127.0.0.1:{port}/blocked")
        assert exc_info.value.reason == "post_commit_cancel"
        assert acquire_returned == 1
        assert post_cancel_fired[0] >= 1
        assert server_hits == 0
        assert limiter.get_budget("run-post-cancel") == (1, 10)

        # Case 2: deadline expiry at post-OP_AutoCommit COMMIT progress tick -> acquire_scoped returns cleanly.
        now_exp = [100.0]
        guard_exp = RunGuard(110.0, mono_clock=lambda: now_exp[0])
        post_exp_fired = [0]

        def _trigger_expire() -> None:
            post_exp_fired[0] += 1
            now_exp[0] = 120.0

        monkeypatch.setattr(limiter, "_connect", _connect_with_post_commit_hook(_trigger_expire))
        limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "run-post-expire", guard_exp)
        assert post_exp_fired[0] >= 1
        assert limiter.get_budget("run-post-expire") == (1, 10)

        # Case 3: defense-in-depth — even if SQLite raises OperationalError('interrupted')
        # after OP_AutoCommit flipped in_transaction=False, acquire_scoped does not misreport it.
        guard_int = RunGuard(time.monotonic() + 30.0)
        monkeypatch.setattr(
            limiter,
            "_connect",
            _connect_with_post_commit_hook(
                lambda: guard_int.cancel("late_int"), force_interrupt=True
            ),
        )
        limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "run-post-interrupt", guard_int)
        assert limiter.get_budget("run-post-interrupt") == (1, 10)

        conn = sqlite3.connect(db_path)
        adm_count = conn.execute("SELECT COUNT(*) FROM admissions").fetchone()[0]
        conn.close()
        assert adm_count == 3
    finally:
        guard_cancel.close()
        client.close()
        srv.shutdown()
        srv.server_close()


def test_acquire_scoped_fts5_commit_sync_interrupt_and_cancel_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-126 High: FTS5 commit-time xSync flips in_transaction=False before durability.

    (1) External SQLITE_INTERRUPT during FTS5 xSync with live guard rolls back (0 rows, used=0),
        raises RateLimitUnavailable (NEVER returns success), and sends 0 HTTP requests.
    (2) Guard cancellation or deadline expiry during FTS5 xSync (in_transaction=False) is
        interrupted by _progress_guard(), rolls back (0 rows, used=0), and raises RunAborted.
    """
    db_path = tmp_path / "fts5_rl.db"
    limiter = SharedSlidingWindowRateLimiter(db_path, max_calls=120, window=60.0)
    limiter.register_budget("run-fts-ext", 10)
    limiter.register_budget("run-fts-cancel", 10)
    limiter.register_budget("run-fts-expire", 10)

    # Add an FTS5 audit table + trigger so COMMIT executes commit-time xSync ticks with in_transaction=False.
    setup_conn = sqlite3.connect(db_path)
    setup_conn.execute("CREATE VIRTUAL TABLE admissions_fts USING fts5(source, klass)")
    setup_conn.execute(
        "CREATE TRIGGER admissions_ai AFTER INSERT ON admissions "
        "BEGIN INSERT INTO admissions_fts(source, klass) VALUES (new.source, new.klass); END"
    )
    setup_conn.commit()
    setup_conn.close()

    def _connect_with_xsync_hook(
        on_first_false_tx_tick: Any, *, force_interrupt: bool = False
    ) -> Any:
        def _hooked_connect(*, timeout: float | None = None) -> sqlite3.Connection:
            eff = (
                limiter._busy_timeout
                if timeout is None
                else max(0.001, min(limiter._busy_timeout, timeout))
            )

            class _FtsHookConn(sqlite3.Connection):
                def __init__(self, *args: Any, **kwargs: Any) -> None:
                    super().__init__(*args, **kwargs)
                    self.in_commit = False
                    self.fired = False

                def set_progress_handler(self, handler: Any, n: int) -> None:  # type: ignore[override]
                    if handler is None or n == 0:
                        super().set_progress_handler(None, 0)
                        return

                    def _wrapped() -> int:
                        if self.in_commit and not self.in_transaction and not self.fired:
                            self.fired = True
                            on_first_false_tx_tick()
                            if force_interrupt:
                                return 1
                        return int(handler())

                    super().set_progress_handler(_wrapped, n)

                def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
                    is_commit = sql.strip().upper() == "COMMIT"
                    if is_commit:
                        self.in_commit = True
                    try:
                        return super().execute(sql, *args, **kwargs)
                    finally:
                        if is_commit:
                            self.in_commit = False

            conn = sqlite3.connect(
                db_path, timeout=eff, isolation_level=None, factory=_FtsHookConn
            )
            conn.execute(f"PRAGMA busy_timeout = {max(0, int(eff * 1000))}")
            return conn

        return _hooked_connect

    # (1) External interrupt during commit-time FTS5 xSync while guard is still live:
    # SQLite rolls back (0 rows, used=0); must raise RateLimitUnavailable and send 0 HTTP.
    server_hits = 0

    class _ZeroHttpHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal server_hits
            server_hits += 1
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_ZeroHttpHandler)
    live_guard = RunGuard(time.monotonic() + 30.0)
    exclusive = live_guard.open_run_transport()
    client = httpx.Client()
    admitted = tickflow_admission._AdmittedHttp(client)
    scoped_ext = ScopedLimiter(
        limiter, run_key="run-fts-ext", guard=live_guard, transport=exclusive
    )

    try:
        ext_hook_seen = [0]
        monkeypatch.setattr(
            limiter,
            "_connect",
            _connect_with_xsync_hook(
                lambda: ext_hook_seen.__setitem__(0, ext_hook_seen[0] + 1),
                force_interrupt=True,
            ),
        )
        with (
            tickflow_admission.admission_scope(scoped_ext, prepaid=0),
            pytest.raises(RateLimitUnavailable),
        ):
            admitted.request("GET", f"http://127.0.0.1:{port}/uncharged")
        assert ext_hook_seen[0] == 1
        assert server_hits == 0
        assert limiter.get_budget("run-fts-ext") == (0, 10)

        # (2a) Guard cancellation during FTS5 xSync (in_transaction=False, before durability):
        # _progress_guard() interrupts it cleanly -> rollback (0 rows, used=0) + RunAborted.
        guard_cancel = RunGuard(time.monotonic() + 30.0)
        cancel_seen = [0]

        def _cancel_during_xsync() -> None:
            cancel_seen[0] += 1
            guard_cancel.cancel("cancel_in_fts_xsync")

        monkeypatch.setattr(
            limiter, "_connect", _connect_with_xsync_hook(_cancel_during_xsync)
        )
        with pytest.raises(RunAborted) as exc_info:
            limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "run-fts-cancel", guard_cancel)
        assert exc_info.value.reason == "cancel_in_fts_xsync"
        assert cancel_seen[0] == 1
        assert limiter.get_budget("run-fts-cancel") == (0, 10)

        # (2b) Guard deadline expiry during FTS5 xSync (in_transaction=False, before durability):
        # _progress_guard() interrupts it cleanly -> rollback (0 rows, used=0) + RunAborted.
        now_exp = [100.0]
        guard_exp = RunGuard(110.0, mono_clock=lambda: now_exp[0])
        expire_seen = [0]

        def _expire_during_xsync() -> None:
            expire_seen[0] += 1
            now_exp[0] = 120.0

        monkeypatch.setattr(
            limiter, "_connect", _connect_with_xsync_hook(_expire_during_xsync)
        )
        with pytest.raises(RunAborted) as exp_exc:
            limiter.acquire_scoped(BACKGROUND_SCAN_CLASS, "run-fts-expire", guard_exp)
        assert exp_exc.value.reason == "timeout"
        assert expire_seen[0] == 1
        assert limiter.get_budget("run-fts-expire") == (0, 10)

        conn = sqlite3.connect(db_path)
        adm_count = conn.execute("SELECT COUNT(*) FROM admissions").fetchone()[0]
        fts_count = conn.execute("SELECT COUNT(*) FROM admissions_fts").fetchone()[0]
        conn.close()
        assert adm_count == 0
        assert fts_count == 0
    finally:
        live_guard.close()
        client.close()
        srv.shutdown()
        srv.server_close()


def test_acquire_scoped_two_writer_fts5_interleaving_never_aliases_other_writers_spend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-128 High: Writer B reusing A's rowid/run_key/source/klass/ts must NEVER satisfy A's check."""
    db_path = tmp_path / "fts5_two_writer_rl.db"
    # Frozen clock guarantees Writer A and Writer B produce identical ts values.
    limiter_a = SharedSlidingWindowRateLimiter(
        db_path, max_calls=120, window=60.0, _clock=lambda: 1000.0
    )
    limiter_b = SharedSlidingWindowRateLimiter(
        db_path, max_calls=120, window=60.0, _clock=lambda: 1000.0
    )
    limiter_a.register_budget("run-shared", 10)

    setup_conn = sqlite3.connect(db_path)
    setup_conn.execute("CREATE VIRTUAL TABLE admissions_fts USING fts5(source, klass)")
    setup_conn.execute(
        "CREATE TRIGGER admissions_ai AFTER INSERT ON admissions "
        "BEGIN INSERT INTO admissions_fts(source, klass) VALUES (new.source, new.klass); END"
    )
    setup_conn.commit()
    setup_conn.close()

    server_hits = 0
    seen_paths: list[str] = []

    class _CountingHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal server_hits
            server_hits += 1
            seen_paths.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_CountingHandler)
    guard_a = RunGuard(time.monotonic() + 30.0)
    guard_b = RunGuard(time.monotonic() + 30.0)
    transport_a = guard_a.open_run_transport()
    transport_b = guard_b.open_run_transport()
    client_a = httpx.Client()
    client_b = httpx.Client()
    admitted_a = tickflow_admission._AdmittedHttp(client_a)
    admitted_b = tickflow_admission._AdmittedHttp(client_b)
    scoped_a = ScopedLimiter(
        limiter_a, run_key="run-shared", guard=guard_a, transport=transport_a
    )
    scoped_b = ScopedLimiter(
        limiter_b, run_key="run-shared", guard=guard_b, transport=transport_b
    )

    writer_b_ran = [False]
    writer_b_status: list[int] = []

    def _run_writer_b_before_a_lookup() -> None:
        if writer_b_ran[0]:
            return
        writer_b_ran[0] = True
        with tickflow_admission.admission_scope(scoped_b, prepaid=0):
            resp_b = admitted_b.request("GET", f"http://127.0.0.1:{port}/writer-b")
            writer_b_status.append(resp_b.status_code)

    def _connect_a(*, timeout: float | None = None) -> sqlite3.Connection:
        eff = (
            limiter_a._busy_timeout
            if timeout is None
            else max(0.001, min(limiter_a._busy_timeout, timeout))
        )

        class _WriterAConn(sqlite3.Connection):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self.in_commit = False
                self.interrupted_once = False

            def set_progress_handler(self, handler: Any, n: int) -> None:  # type: ignore[override]
                if handler is None or n == 0:
                    super().set_progress_handler(None, 0)
                    return

                def _wrapped() -> int:
                    if self.in_commit and not self.in_transaction and not self.interrupted_once:
                        self.interrupted_once = True
                        return 1
                    return int(handler())

                super().set_progress_handler(_wrapped, n)

            def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
                if "SELECT 1 FROM admissions WHERE token = ?" in sql:
                    # Interleave Writer B right after A rolled back and BEFORE A verifies!
                    _run_writer_b_before_a_lookup()
                is_commit = sql.strip().upper() == "COMMIT"
                if is_commit:
                    self.in_commit = True
                try:
                    return super().execute(sql, *args, **kwargs)
                finally:
                    if is_commit:
                        self.in_commit = False

        conn = sqlite3.connect(
            db_path, timeout=eff, isolation_level=None, factory=_WriterAConn
        )
        conn.execute(f"PRAGMA busy_timeout = {max(0, int(eff * 1000))}")
        return conn

    monkeypatch.setattr(limiter_a, "_connect", _connect_a)

    try:
        with (
            tickflow_admission.admission_scope(scoped_a, prepaid=0),
            pytest.raises(RateLimitUnavailable),
        ):
            admitted_a.request("GET", f"http://127.0.0.1:{port}/writer-a")

        assert writer_b_ran[0] is True
        assert writer_b_status == [200]
        assert server_hits == 1
        assert seen_paths == ["/writer-b"]
        assert limiter_a.get_budget("run-shared") == (1, 10)

        conn = sqlite3.connect(db_path)
        rows = conn.execute(
            "SELECT rowid, source, ts, klass, token FROM admissions"
        ).fetchall()
        conn.close()
        assert len(rows) == 1
        # Confirm Writer B truly reused rowid 1 with identical (source, ts, klass).
        assert rows[0][:4] == (1, "tickflow", 1000.0, BACKGROUND_SCAN_CLASS)
        assert len(rows[0][4]) == 32
    finally:
        guard_a.close()
        guard_b.close()
        client_a.close()
        client_b.close()
        srv.shutdown()
        srv.server_close()


# ============================================ Task 5.7 remaining invariants


def _mp_scoped_worker(db_path_str: str, run_key: str, attempts: int, out_q: Any) -> None:
    """Top-level multiprocessing worker for cross-process atomic ``acquire_scoped`` test."""
    lim = SharedSlidingWindowRateLimiter(
        Path(db_path_str), max_calls=46, window=60.0, busy_timeout=5.0
    )
    # Tight 0.35s guard so callers stop cleanly once the 6 background slots (46 - 40) fill!
    guard = RunGuard(time.monotonic() + 0.35)
    admitted = 0
    for _ in range(attempts):
        try:
            lim.acquire_scoped(BACKGROUND_SCAN_CLASS, run_key, guard, foreground_reserve=40)
            admitted += 1
        except (RunAborted, AdmissionBudgetExceeded):
            break
    out_q.put(admitted)


def test_cross_process_atomic_scoped_quota(tmp_path: Path) -> None:
    """Task 5.7: two OS processes sharing one SQLite rate_limit.db never exceed bg_cap (max - 40)."""
    import multiprocessing

    db_path = tmp_path / "mp_rl.db"
    lim = SharedSlidingWindowRateLimiter(db_path, max_calls=46, window=60.0)
    lim.register_budget("run-mp", 50)

    ctx = multiprocessing.get_context("spawn")
    q: Any = ctx.Queue()
    p1 = ctx.Process(target=_mp_scoped_worker, args=(str(db_path), "run-mp", 10, q))
    p2 = ctx.Process(target=_mp_scoped_worker, args=(str(db_path), "run-mp", 10, q))
    p1.start()
    p2.start()
    p1.join(timeout=15.0)
    p2.join(timeout=15.0)
    assert p1.exitcode == 0 and p2.exitcode == 0

    total_admitted = q.get(timeout=2.0) + q.get(timeout=2.0)
    # max_calls=46, foreground_reserve=40 -> bg_cap=6 across both processes combined!
    assert total_admitted == 6
    assert lim.get_budget("run-mp") == (6, 50)
    # All 40 foreground slots remain immediately available!
    for _ in range(40):
        lim.acquire()


def test_cancel_during_nonblocking_connect_and_response_header_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 5.7: cancel during non-blocking connect (<100ms) & while awaiting response headers (no Response yet)."""
    import errno as errno_mod

    import app.services.indicators_run_guard as guard_mod

    # (a) Non-blocking connect stalled in EINPROGRESS -> cancel aborts promptly (<0.25s).
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    c_port = listener.getsockname()[1]
    listener.listen(4)

    real_socket = socket.socket
    entered_poll = threading.Event()

    class _SlowConnectSock(real_socket):
        def connect_ex(self, addr: Any) -> int:
            super().connect_ex(addr)
            return errno_mod.EINPROGRESS

    def _slow_select_wait(sock: socket.socket, want: Any, timeout: float) -> bool:
        entered_poll.set()
        time.sleep(min(timeout, 0.05))
        return False

    guard_c = RunGuard(time.monotonic() + 30.0)
    fence_c = Fence(lock=guard_c._lock)
    backend_c = WatchdogBackend(fence=fence_c, guard=guard_c)
    c_errs: list[BaseException] = []

    monkeypatch.setattr(guard_mod.socket, "socket", _SlowConnectSock)
    monkeypatch.setattr(guard_mod, "_select_wait", _slow_select_wait)

    def _run_connect() -> None:
        try:
            with guard_c.begin_attempt(timeout_s=10.0):
                backend_c.connect_tcp("127.0.0.1", c_port, timeout=10.0)
        except BaseException as exc:  # noqa: BLE001
            c_errs.append(exc)

    try:
        t_c = threading.Thread(target=_run_connect)
        t_c.start()
        assert entered_poll.wait(timeout=2.0)
        t0 = time.monotonic()
        guard_c.cancel("cancel_connect")
        fence_c.seal_and_drain()
        t_c.join(timeout=2.0)
        assert not t_c.is_alive()
        assert time.monotonic() - t0 < 0.3
        assert len(c_errs) == 1 and isinstance(c_errs[0], RunAborted)
    finally:
        monkeypatch.undo()
        listener.close()
        guard_c.close()

    # (b) Server accepts HTTP request and withholds ALL response headers (no httpx.Response yet) ->
    #     guard.cancel() shuts down the registered socket and aborts immediately!
    hdr_received = threading.Event()
    hdr_release = threading.Event()

    class _NoHeadersHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            hdr_received.set()
            hdr_release.wait(timeout=5.0)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, h_port = _start_http_server(_NoHeadersHandler)
    guard_h = RunGuard(time.monotonic() + 30.0)
    exclusive_h = guard_h.open_run_transport()
    client_h = httpx.Client()
    admitted_h = tickflow_admission._AdmittedHttp(client_h)
    h_errs: list[BaseException] = []

    class _NoopLim:
        def acquire(self) -> None:
            pass

    def _run_hdr_wait() -> None:
        try:
            with tickflow_admission.admission_scope(
                _NoopLim(), prepaid=0, guard=guard_h, transport=exclusive_h
            ):
                admitted_h.request("GET", f"http://127.0.0.1:{h_port}/stall-headers")
        except BaseException as exc:  # noqa: BLE001
            h_errs.append(exc)

    try:
        t_h = threading.Thread(target=_run_hdr_wait)
        t_h.start()
        assert hdr_received.wait(timeout=2.0)
        t0 = time.monotonic()
        guard_h.cancel("cancel_before_headers")
        t_h.join(timeout=2.0)
        assert not t_h.is_alive()
        assert time.monotonic() - t0 < 0.35
        assert len(h_errs) == 1 and isinstance(h_errs[0], RunAborted)
    finally:
        hdr_release.set()
        guard_h.close()
        client_h.close()
        srv.shutdown()
        srv.server_close()


def test_cumulative_presend_deadline_not_reset_per_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 5.7: connect 0.12s + write 0.12s + stalled headers under 0.35s total aborts at ~0.35s."""
    release_srv = threading.Event()

    class _StallHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            release_srv.wait(timeout=5.0)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_StallHandler)
    guard = RunGuard(time.monotonic() + 0.35)
    exclusive = guard.open_run_transport()
    pool: SealedWatchdogPool = exclusive._pool  # type: ignore[assignment]
    backend = pool._network_backend
    orig_connect = backend.connect_tcp

    def _delayed_connect(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.12)
        stream = orig_connect(*args, **kwargs)
        orig_write = stream.write

        def _delayed_write(buf: bytes, timeout: float | None = None) -> None:
            time.sleep(0.12)
            return orig_write(buf, timeout=timeout)

        stream.write = _delayed_write  # type: ignore[method-assign]
        return stream

    backend.connect_tcp = _delayed_connect  # type: ignore[method-assign]
    client = httpx.Client(timeout=httpx.Timeout(10.0))
    admitted = tickflow_admission._AdmittedHttp(client)

    class _NoopLim:
        def acquire(self) -> None:
            pass

    try:
        t0 = time.monotonic()
        with (
            tickflow_admission.admission_scope(
                _NoopLim(), prepaid=0, guard=guard, transport=exclusive
            ),
            pytest.raises(RunAborted),
        ):
            admitted.request("GET", f"http://127.0.0.1:{port}/cumulative")
        elapsed = time.monotonic() - t0
        # Total time must reflect ONE 0.35s budget (NOT 0.35s per phase = 1.05s+).
        assert 0.25 <= elapsed < 0.70
    finally:
        release_srv.set()
        guard.close()
        client.close()
        srv.shutdown()
        srv.server_close()


def test_prewarmed_shared_pool_untouched_and_abandoned_worker_zero_http(
    tmp_path: Path,
) -> None:
    """Task 5.7: scan never reuses pre-warmed shared keepalive sockets; abandoned thread sends 0 HTTP."""
    client_ports: list[tuple[str, int]] = []

    class _PortHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            client_ports.append((self.path, self.client_address[1]))
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_PortHandler)
    shared_client = httpx.Client()
    shared_pool = shared_client._transport._pool  # type: ignore[union-attr]
    shared_backend_before = shared_pool._network_backend
    admitted = tickflow_admission._AdmittedHttp(shared_client)

    rl = SharedSlidingWindowRateLimiter(tmp_path / "warm_rl.db", max_calls=120, window=60.0)
    rl.register_budget("run-warm", 10)
    guard = RunGuard(time.monotonic() + 30.0)
    exclusive = guard.open_run_transport()
    scoped = ScopedLimiter(rl, run_key="run-warm", guard=guard, transport=exclusive)

    try:
        # Foreground request pre-warms a keepalive socket in shared_client's pool.
        r_fg = admitted.request("GET", f"http://127.0.0.1:{port}/fg-warm")
        assert r_fg.status_code == 200
        fg_port = client_ports[-1][1]
        shared_conns_before = list(shared_pool._connections)
        assert len(shared_conns_before) == 1

        # Scan request MUST open its own WatchdogBackend socket (different client port!),
        # leaving shared_client's pool, connections, and network_backend completely untouched!
        with tickflow_admission.admission_scope(scoped, prepaid=0):
            r_bg = admitted.request("GET", f"http://127.0.0.1:{port}/bg-scan")
        assert r_bg.status_code == 200
        bg_port = client_ports[-1][1]
        assert bg_port != fg_port
        assert shared_pool._network_backend is shared_backend_before
        assert list(shared_pool._connections) == shared_conns_before

        # Close run guard (end of attempt): abandoned worker thread trying to send gets PoolClosed & 0 HTTP!
        hits_before_close = len(client_ports)
        guard.close()
        with (
            tickflow_admission.admission_scope(scoped, prepaid=0),
            pytest.raises(RunAborted),
        ):
            admitted.request("GET", f"http://127.0.0.1:{port}/abandoned")
        assert len(client_ports) == hits_before_close
    finally:
        guard.close()
        shared_client.close()
        srv.shutdown()
        srv.server_close()


async def test_d8_order_lock_gate_before_roster_and_rate_limit_unavailable_preserves_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Task 5.7 + T-136 HIGH #3 / MEDIUM #5: real loopback HTTP + _AdmittedHttp + unopenable quota DB.

    1. D8 order: real exchange scan hits loopback /benchmarks twice BEFORE /members via _AdmittedHttp.
    2. Real unopenable quota DB outage (replacing rl.db with a directory!):
       - Outage at Step 4 (register_budget): runner.run_job transitions ledger to
         failed/rate_limit_unavailable, JobRun.error is sanitized IndicatorScanFailed (no raw path), 0 HTTP.
       - Mid-scan outage before Slice 2: Slice 1's 100 rows stay durable in daily_indicators,
         ledger transitions to failed/rate_limit_unavailable (not stuck running), JobRun.error sanitized.
    3. Two real exchange scopes (cn_stock + etf) running via real _AdmittedHttp + MarketDataProvider
       under simulated foreground load preserve >=40 foreground headroom and apply smooth pacing.
    """
    import dataclasses
    from datetime import date as dt_date

    import numpy as np
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from app.core.analytics_db import AnalyticsDatabase
    from app.core.config import Settings
    from app.core.database import Base, _add_missing_columns
    from app.models.analytics import DailyIndicator, DailyIndicatorRun
    from app.models.instrument import Instrument
    from app.models.scheduled_job import JobRun, ScheduledJob
    from app.models.user import User
    from app.services.scheduler.context import JobContext
    from app.services.scheduler.jobs.daily_indicators_scan import (
        JOB_NAME,
        IndicatorScanFailed,
        run_daily_indicators_scan,
    )
    from app.services.scheduler.registry import job_registry
    from app.services.scheduler.runner import JobRuntime, run_job

    # Real loopback HTTP server recording every scan HTTP path AND verifying in SQLite
    # that `analytics_locks('daily_indicators_scan')` holds a LIVE lock matching an active
    # running ledger row BEFORE any HTTP request is served (T-138 MEDIUM #5).
    primary_path = tmp_path / "p.db"
    analytics_path = tmp_path / "a.db"
    rl_path = tmp_path / "rl.db"
    http_paths: list[str] = []
    lock_verified_on_http: list[tuple[str, bool]] = []
    active_now_ref: list[Callable[[], datetime]] = [
        lambda: datetime(2026, 4, 20, 10, 5, 0, tzinfo=UTC).replace(tzinfo=None)
    ]

    class _ScanLoopbackHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            http_paths.append(self.path)
            now_str = active_now_ref[0]().strftime("%Y-%m-%d %H:%M:%S.%f")
            c_chk = sqlite3.connect(
                f"file:{analytics_path}?mode=ro", uri=True, isolation_level=None
            )
            try:
                lk_row = c_chk.execute(
                    "SELECT l.holder_run_id, l.holder_token, l.lease_until, r.run_token, r.status "
                    "FROM analytics_locks l "
                    "JOIN daily_indicator_runs r ON r.run_id = l.holder_run_id "
                    "WHERE l.name = 'daily_indicators_scan'"
                ).fetchone()
            finally:
                c_chk.close()
            lock_ok = (
                lk_row is not None
                and lk_row[1] == lk_row[3]
                and lk_row[4] == "running"
                and str(lk_row[2]) > now_str
            )
            lock_verified_on_http.append((self.path, lock_ok))
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv, port = _start_http_server(_ScanLoopbackHandler)
    shared_client = httpx.Client()
    admitted_http = tickflow_admission._AdmittedHttp(shared_client)

    p_eng = create_async_engine(f"sqlite+aiosqlite:///{primary_path}")
    p_sm = async_sessionmaker(p_eng, class_=AsyncSession, expire_on_commit=False)
    adb = AnalyticsDatabase(
        analytics_url=f"sqlite+aiosqlite:///{analytics_path}",
        primary_url=f"sqlite+aiosqlite:///{primary_path}",
        rate_limit_db_path=str(rl_path),
    )
    rl = SharedSlidingWindowRateLimiter(rl_path, max_calls=120, window=60.0)
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{primary_path}",
        analytics_database_url=f"sqlite+aiosqlite:///{analytics_path}",
        rate_limit_db_path=str(rl_path),
        daily_indicator_exchange_domains=["cn_stock", "etf"],
        daily_indicator_roster_baseline={"etf": {"SSE": 1, "SZSE": 1}},
    )

    import app.models  # noqa: F401

    async with p_eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_add_missing_columns)
    assert await adb.init_analytics_db() is True

    session_t = dt_date(2026, 4, 20)

    def _make_df(n: int = 160) -> pd.DataFrame:
        dates = pd.bdate_range(end=pd.Timestamp(session_t), periods=n)
        c = 10.0 * (1.0 + 0.002 * np.arange(n, dtype=float))
        return pd.DataFrame(
            {
                "open": c,
                "high": c * 1.01,
                "low": c * 0.99,
                "close": c,
                "volume": np.full(n, 1e6),
                "amount": c * 1e6,
            },
            index=dates,
        )

    def _real_http_batch_klines(codes: list[str], **kwargs: Any) -> dict[str, pd.DataFrame]:
        tag = "benchmarks" if "510300.SH" in codes else "klines"
        resp = admitted_http.request("GET", f"http://127.0.0.1:{port}/{tag}")
        assert resp.status_code == 200
        n_bars = 40 if tag == "benchmarks" else 160
        return {c: _make_df(n_bars) for c in codes}

    monkeypatch.setattr(provider_mod, "batch_klines", _real_http_batch_klines)

    try:
        # (1) D8 order over REAL MarketDataProvider(admit_at_transport=True) -> _AdmittedHttp -> loopback:
        #     two benchmark HTTP reads MUST happen BEFORE /members!
        now_t = [datetime(2026, 4, 20, 10, 5, 0, tzinfo=UTC).replace(tzinfo=None)]
        active_now_ref[0] = lambda: now_t[0]

        async def _vsleep(sec: float) -> None:
            now_t[0] = now_t[0] + timedelta(seconds=sec)

        def _real_http_get_members_empty(group: str, *, source: str = "tickflow") -> pd.DataFrame:
            resp = admitted_http.request("GET", f"http://127.0.0.1:{port}/members/{group}")
            assert resp.status_code == 200
            return pd.DataFrame({"code": []})

        async with p_sm() as db:
            ctx = JobContext(db=db, kline=None, settings=settings)  # type: ignore[arg-type]
            with pytest.raises(IndicatorScanFailed) as exc_ord:
                await run_daily_indicators_scan(
                    ctx,
                    None,
                    scope_type="cn_stock",
                    universe_source="exchange",
                    now_fn=lambda: now_t[0],
                    sleep_fn=_vsleep,
                    analytics_db=adb,
                    shared_limiter=rl,
                    get_members_fn=_real_http_get_members_empty,
                )
        assert exc_ord.value.error_code == "roster_truncated"
        assert http_paths == ["/benchmarks", "/benchmarks", "/members/cn_stock"]
        assert lock_verified_on_http == [
            ("/benchmarks", True),
            ("/benchmarks", True),
            ("/members/cn_stock", True),
        ]

        # (2a) REAL unopenable quota DB path (a directory!) from Step 4 via real runner.run_job:
        #      ledger MUST end failed/rate_limit_unavailable (NOT running!), JobRun.error sanitized
        #      with ZERO raw path leakage, and 0 HTTP requests!
        unopenable_rl_dir = tmp_path / "broken_rl_is_dir"
        unopenable_rl_dir.mkdir()
        broken_rl = SharedSlidingWindowRateLimiter(unopenable_rl_dir, max_calls=120, window=60.0)

        monkeypatch.setattr("app.services.scheduler.runner.async_session", p_sm)
        monkeypatch.setattr("app.core.analytics_db._default_db", adb)

        async with p_sm() as db:
            j_broken = ScheduledJob(
                name="broken-rl-job",
                job_name=JOB_NAME,
                code="600519.SH",
                frequency="1d",
                trigger_kind="fixed_time",
                trigger_params={"time": "15:43"},
                params={"scope_type": "cn_stock"},
                channels=[],
                enabled=True,
            )
            db.add(j_broken)
            await db.commit()
            await db.refresh(j_broken)

        orig_spec = job_registry.get(JOB_NAME)

        async def _broken_job_fn(ctx_j: JobContext, state: Any, **kw: Any) -> dict[str, Any]:
            return await run_daily_indicators_scan(
                ctx_j,
                state,
                code=kw.get("code"),
                scope_type=kw.get("scope_type"),
                now_fn=lambda: datetime(2026, 4, 20, 10, 6, 0, tzinfo=UTC).replace(tzinfo=None),
                analytics_db=adb,
                shared_limiter=broken_rl,
            )

        monkeypatch.setitem(
            job_registry._jobs, JOB_NAME, dataclasses.replace(orig_spec, fn=_broken_job_fn)
        )
        hits_before_2a = len(http_paths)
        rt = JobRuntime(kline=None, settings=settings)  # type: ignore[arg-type]
        await run_job(j_broken.id, rt)
        assert len(http_paths) == hits_before_2a  # 0 HTTP requests!
        async with p_sm() as db:
            jr_2a = (
                await db.execute(select(JobRun).where(JobRun.job_id == j_broken.id))
            ).scalar_one()
            assert jr_2a.status == "error" and jr_2a.error is not None
            assert "IndicatorScanFailed: daily_indicators_scan failed: rate_limit_unavailable (run " in jr_2a.error
            assert str(tmp_path) not in jr_2a.error
        async with adb.analytics_session() as sess:
            r_2a = (
                await sess.execute(
                    select(DailyIndicatorRun).where(
                        DailyIndicatorRun.session_date == session_t,
                        DailyIndicatorRun.scope_key == "code:cn_stock:600519.SH",
                    )
                )
            ).scalar_one()
            assert r_2a.status == "failed" and r_2a.error_code == "rate_limit_unavailable"

        # (2b) Mid-scan REAL quota DB outage (unlink rl_mid.db & replace with a directory right before Slice 2!):
        #      Slice 1 commits 100 rows over real loopback HTTP -> Slice 2 hits real RateLimitUnavailable ->
        #      ledger transitions to failed/rate_limit_unavailable, JobRun.error sanitized (no raw path),
        #      and Slice 1's 100 committed rows stay durable!
        async with p_sm() as db:
            u = User(
                username="rl_u",
                hashed_password="x",
                subject_id="11111111-1111-4111-8111-111111111111",
            )
            db.add(u)
            await db.flush()
            for i in range(110):  # 3 chunks of 50; max_rpm=10 -> 2 chunks in Slice 1, 1 chunk in Slice 2!
                db.add(Instrument(user_id=u.id, type="cn_stock", code=f"60{i:04d}.SH", name=f"S{i}"))
            j_mid = ScheduledJob(
                name="mid-outage-job",
                job_name=JOB_NAME,
                frequency="1d",
                trigger_kind="fixed_time",
                trigger_params={"time": "15:43"},
                params={"scope_type": "cn_stock", "max_rpm": 10, "retry_rounds": 1},
                channels=[],
                enabled=True,
            )
            db.add(j_mid)
            await db.commit()
            await db.refresh(j_mid)

        mid_rl_path = tmp_path / "mid_rl.db"
        mid_rl = SharedSlidingWindowRateLimiter(mid_rl_path, max_calls=120, window=60.0)
        now_t2 = [datetime(2026, 4, 20, 10, 10, 0, tzinfo=UTC).replace(tzinfo=None)]
        active_now_ref[0] = lambda: now_t2[0]
        kline_calls_2b = [0]

        def _break_store_on_slice2(codes: list[str], **kwargs: Any) -> dict[str, pd.DataFrame]:
            tag = "benchmarks" if "510300.SH" in codes else "klines"
            if tag == "klines":
                kline_calls_2b[0] += 1
                if kline_calls_2b[0] == 3:
                    # Physically corrupt/replace the SQLite quota store with a directory!
                    for suf in ("", "-wal", "-shm"):
                        Path(f"{mid_rl_path}{suf}").unlink(missing_ok=True)
                    mid_rl_path.mkdir()
            resp = admitted_http.request("GET", f"http://127.0.0.1:{port}/{tag}")
            assert resp.status_code == 200
            return {c: _make_df(40 if tag == "benchmarks" else 160) for c in codes}

        monkeypatch.setattr(provider_mod, "batch_klines", _break_store_on_slice2)

        async def _vsleep2(sec: float) -> None:
            now_t2[0] = now_t2[0] + timedelta(seconds=sec)

        async def _mid_job_fn(ctx_j: JobContext, state: Any, **kw: Any) -> dict[str, Any]:
            return await run_daily_indicators_scan(
                ctx_j,
                state,
                scope_type=kw.get("scope_type"),
                max_rpm=kw.get("max_rpm", 10),
                retry_rounds=kw.get("retry_rounds", 1),
                now_fn=lambda: now_t2[0],
                sleep_fn=_vsleep2,
                analytics_db=adb,
                shared_limiter=mid_rl,
            )

        monkeypatch.setitem(
            job_registry._jobs, JOB_NAME, dataclasses.replace(orig_spec, fn=_mid_job_fn)
        )
        await run_job(j_mid.id, rt)

        async with p_sm() as db:
            jr_2b = (
                await db.execute(select(JobRun).where(JobRun.job_id == j_mid.id))
            ).scalar_one()
            assert jr_2b.status == "error" and jr_2b.error is not None
            assert "IndicatorScanFailed: daily_indicators_scan failed: rate_limit_unavailable (run " in jr_2b.error
            assert str(tmp_path) not in jr_2b.error
        async with adb.analytics_session() as sess:
            r_2b = (
                await sess.execute(
                    select(DailyIndicatorRun).where(
                        DailyIndicatorRun.session_date == session_t,
                        DailyIndicatorRun.scope_key == "scope:cn_stock:catalogue",
                    )
                )
            ).scalar_one()
            assert r_2b.status == "failed" and r_2b.error_code == "rate_limit_unavailable"
            stored_cnt = len(
                (
                    await sess.execute(
                        select(DailyIndicator.code).where(DailyIndicator.session_date == session_t)
                    )
                )
                .scalars()
                .all()
            )
            assert stored_cnt == 100  # Slice 1's 100 rows preserved!

        # (3) Two REAL exchange scopes (cn_stock + etf) running via real _AdmittedHttp + MarketDataProvider
        #     under simulated foreground load (35 foreground admissions): foreground reserve >= 40 stays open!
        monkeypatch.setattr(provider_mod, "batch_klines", _real_http_batch_klines)
        day_ex = dt_date(2026, 4, 21)
        now_ex = [datetime(2026, 4, 21, 10, 5, 0, tzinfo=UTC).replace(tzinfo=None)]
        active_now_ref[0] = lambda: now_ex[0]
        ex_sleeps: list[float] = []

        async def _ex_vsleep(sec: float) -> None:
            ex_sleeps.append(sec)
            now_ex[0] = now_ex[0] + timedelta(seconds=sec)

        fg_rl_path = tmp_path / "fg_real_rl.db"
        fg_rl = SharedSlidingWindowRateLimiter(
            fg_rl_path,
            max_calls=120,
            window=60.0,
            _clock=lambda: now_ex[0].replace(tzinfo=UTC).timestamp(),
            _sleep=lambda dt: now_ex.__setitem__(0, now_ex[0] + timedelta(seconds=dt)),
        )
        # Simulated foreground traffic: 35 admissions.
        for _ in range(35):
            fg_rl.acquire()

        def _ex_members(group: str, *, source: str = "tickflow") -> pd.DataFrame:
            resp = admitted_http.request("GET", f"http://127.0.0.1:{port}/members/{group}")
            assert resp.status_code == 200
            if group == "cn_etf":
                return pd.DataFrame(
                    {"code": ["510300.SH", "159919.SZ"], "name": ["HS300", "HS300SZ"]}
                )
            return pd.DataFrame(
                {
                    "code": [f"60{i:04d}.SH" for i in range(2)]
                    + [f"00{i:04d}.SZ" for i in range(2)],
                    "name": ["S0", "S1", "Z0", "Z1"],
                }
            )

        ex_settings = Settings(
            database_url=f"sqlite+aiosqlite:///{primary_path}",
            analytics_database_url=f"sqlite+aiosqlite:///{analytics_path}",
            rate_limit_db_path=str(fg_rl_path),
            daily_indicator_exchange_domains=["cn_stock", "etf"],
            daily_indicator_roster_baseline={
                "cn_stock": {"SSE": 2, "SZSE": 2},
                "etf": {"SSE": 1, "SZSE": 1},
            },
        )
        monkeypatch.setattr(
            "app.services.scheduler.jobs.daily_indicators_scan.get_settings",
            lambda: ex_settings,
        )
        session_t = day_ex
        async with p_sm() as db:
            ctx_ex = JobContext(db=db, kline=None, settings=ex_settings)  # type: ignore[arg-type]
            r_stock = await run_daily_indicators_scan(
                ctx_ex,
                None,
                scope_type="cn_stock",
                universe_source="exchange",
                max_rpm=20,
                retry_rounds=1,
                now_fn=lambda: now_ex[0],
                sleep_fn=_ex_vsleep,
                analytics_db=adb,
                shared_limiter=fg_rl,
                get_members_fn=_ex_members,
            )
            r_etf = await run_daily_indicators_scan(
                ctx_ex,
                None,
                scope_type="etf",
                universe_source="exchange",
                max_rpm=20,
                retry_rounds=1,
                now_fn=lambda: now_ex[0],
                sleep_fn=_ex_vsleep,
                analytics_db=adb,
                shared_limiter=fg_rl,
                get_members_fn=_ex_members,
            )
        assert r_stock["state"]["status"] == "complete" and r_stock["state"]["verified"] == 4
        assert r_etf["state"]["status"] == "complete" and r_etf["state"]["verified"] == 2

        # Verify real admissions recorded both exchange scans (4 reqs each: 2 bench + 1 members + 1 klines)
        # in SQLite run_budgets & sliding-window admissions, while all 40 foreground slots stay unblocked!
        c_rl = sqlite3.connect(fg_rl_path)
        total_bg_used = c_rl.execute("SELECT SUM(used) FROM run_budgets").fetchone()[0]
        bg_in_window = c_rl.execute(
            "SELECT COUNT(*) FROM admissions WHERE klass = ?", (BACKGROUND_SCAN_CLASS,)
        ).fetchone()[0]
        c_rl.close()
        assert total_bg_used == 8
        assert bg_in_window >= 3
        # Every single HTTP request across (1), (2b), and (3) observed an owned live scan lock in SQLite!
        assert len(lock_verified_on_http) == len(http_paths)
        assert all(ok for _, ok in lock_verified_on_http)
        # All 40 reserved foreground slots remain acquirable immediately!
        t_fg0 = now_ex[0]
        for _ in range(40):
            fg_rl.acquire()
        assert now_ex[0] == t_fg0
    finally:
        await adb.dispose_analytics_engine()
        await p_eng.dispose()
        shared_client.close()
        srv.shutdown()
        srv.server_close()
