"""Per-backend-source rate limiting, shared process-wide.

Each data backend can impose its own request-rate cap. tickflow enforces a hard
**120 HTTP requests / 60 s sliding window** per API key — breaching it returns
``请求频率超限 (120/min)`` and, after ``core_data``'s single internal retry,
surfaces the affected codes as "no data" (recovered slowly via the provider's tdx
fallback). That is the root cause of slow, lossy large-universe screens (see
``openspec/changes/screening-tickflow-fetch-pacing``). Other backends (tdx,
nanhua, ...) may carry analogous limits as they come into use.

A :class:`SlidingWindowRateLimiter` admits a caller only when the trailing window
has room, **blocking the calling thread** until it does. The screening/scan fetch
paths run their backend calls off the event loop (``asyncio.to_thread`` +
``ThreadPoolExecutor``), so a blocking ``acquire()`` never stalls the loop.

A :class:`RateLimiterRegistry` holds one limiter per backend *source* name, built
lazily from a registered factory. All consumers using the same registry instance
share each source's limiter, matching the per-API-key limit. The module ships a
process-wide singleton with tickflow registered; :meth:`RateLimiterRegistry.register`
extends it to further backends when their limits are known::

    from app.core.rate_limit import get_rate_limiter_registry
    get_rate_limiter_registry().register(
        "tdx", lambda: SlidingWindowRateLimiter(get_settings().tdx_rate_limit_per_min)
    )

Tests instantiate a fresh registry to stay isolated from the singleton.

The tickflow limiter is a :class:`SharedSlidingWindowRateLimiter`: its window lives
in a small SQLite file, so every process on the host (web workers, the scheduler)
admits through one budget -- the cap is per API key, not per process. If that store
is unavailable it raises :class:`RateLimitUnavailable` rather than admitting locally,
so the aggregate bound holds even when a process is unhealthy.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)

#: Default sliding window (seconds). Most backends throttle per minute.
RATE_WINDOW_SECONDS = 60.0


class RateLimiter(Protocol):
    """Blocks the calling thread until a request may proceed under a backend's cap.

    Any object with an ``acquire()`` method satisfies this structurally, so the
    registry can hold a :class:`SlidingWindowRateLimiter`, a recording wrapper
    for tests, or a future token-bucket / semaphore-based limiter interchangeably
    — only the contract matters, not the class.
    """

    def acquire(self) -> None: ...


class SlidingWindowRateLimiter:
    """Block-and-admit limiter: at most ``max_calls`` per ``window`` seconds.

    ``acquire()`` returns once admitting this call keeps the trailing-window
    count under ``max_calls``; otherwise it sleeps until the oldest prior
    admission ages out of the window, then re-checks. Thread-safe.

    ``_clock`` / ``_sleep`` are injectable so tests can drive virtual time without
    real sleeping.
    """

    def __init__(
        self,
        max_calls: int,
        window: float = RATE_WINDOW_SECONDS,
        *,
        _clock: Callable[[], float] = time.monotonic,
        _sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_calls < 1:
            raise ValueError("max_calls must be >= 1")
        self._max = max_calls
        self._window = window
        self._events: deque[float] = deque()
        self._lock = threading.Lock()
        self._clock = _clock
        self._sleep = _sleep

    @property
    def max_calls(self) -> int:
        return self._max

    @property
    def window(self) -> float:
        return self._window

    def acquire(self) -> None:
        """Block the calling thread until this call can be admitted."""
        while True:
            with self._lock:
                now = self._clock()
                cutoff = now - self._window
                while self._events and self._events[0] <= cutoff:
                    self._events.popleft()
                if len(self._events) < self._max:
                    self._events.append(now)
                    return
                # Window full: wait until the oldest admission ages out, then retry.
                wait = self._events[0] + self._window - now
            if wait > 0:
                self._sleep(wait)


class RateLimitUnavailable(RuntimeError):
    """The shared admission store cannot be reached; the request is not admitted."""


class SharedSlidingWindowRateLimiter:
    """Cross-process block-and-admit limiter backed by SQLite.

    One table of admission timestamps per ``source``. ``acquire()`` takes SQLite's
    write lock (``BEGIN IMMEDIATE``), prunes entries older than the window, and
    either records itself (admitted) or releases the lock and sleeps until the
    oldest admission ages out. The write lock serializes admissions across every
    process using the same file. Timestamps are wall-clock (``time.time``) because
    a monotonic clock is not comparable between processes.

    Any SQLite failure (unopenable path, lock timeout, corrupt file) raises
    :class:`RateLimitUnavailable`; there is deliberately no local fallback.
    """

    _SCHEMA = (
        "CREATE TABLE IF NOT EXISTS admissions (source TEXT NOT NULL, ts REAL NOT NULL)",
        "CREATE INDEX IF NOT EXISTS admissions_source_ts ON admissions (source, ts)",
    )

    def __init__(
        self,
        path: str | Path,
        max_calls: int,
        window: float = RATE_WINDOW_SECONDS,
        *,
        source: str = "tickflow",
        busy_timeout: float = 30.0,
        _clock: Callable[[], float] = time.time,
        _sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_calls < 1:
            raise ValueError("max_calls must be >= 1")
        self._path = Path(path)
        self._max = max_calls
        self._window = window
        self._source = source
        self._busy_timeout = busy_timeout
        self._clock = _clock
        self._sleep = _sleep
        self._initialised = False
        self._init_lock = threading.Lock()
        self._last_warning = 0.0

    @property
    def max_calls(self) -> int:
        return self._max

    @property
    def window(self) -> float:
        return self._window

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self) -> sqlite3.Connection:
        if not self._initialised:
            with self._init_lock:
                if not self._initialised:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    self._initialise()
                    self._initialised = True
        return sqlite3.connect(self._path, timeout=self._busy_timeout, isolation_level=None)

    def _initialise(self) -> None:
        # Switching to WAL does not wait on the busy handler, so when several processes open
        # the store at once the pragma can fail with "database is locked" immediately. Retry
        # within the busy timeout instead of reporting a healthy store as unavailable.
        deadline = time.monotonic() + self._busy_timeout
        while True:
            conn = sqlite3.connect(self._path, timeout=self._busy_timeout, isolation_level=None)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                for statement in self._SCHEMA:
                    conn.execute(statement)
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or time.monotonic() >= deadline:
                    raise
            finally:
                conn.close()
            time.sleep(0.01)

    def _unavailable(self, exc: BaseException) -> RateLimitUnavailable:
        now = time.monotonic()
        if now - self._last_warning >= 60:
            self._last_warning = now
            logger.error("rate_limit.shared_store_unavailable path=%s error=%s", self._path, exc)
        return RateLimitUnavailable(f"shared rate-limit store {self._path} is unavailable: {exc}")

    def acquire(self) -> None:
        """Block until admitted through the shared window; raise if the store is unusable."""
        while True:
            try:
                conn = self._connect()
            except (sqlite3.Error, OSError) as exc:
                raise self._unavailable(exc) from exc
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = self._clock()
                conn.execute("DELETE FROM admissions WHERE source = ? AND ts <= ?", (self._source, now - self._window))
                count, oldest = conn.execute(
                    "SELECT COUNT(*), MIN(ts) FROM admissions WHERE source = ?", (self._source,)
                ).fetchone()
                if count < self._max:
                    conn.execute("INSERT INTO admissions (source, ts) VALUES (?, ?)", (self._source, now))
                    conn.execute("COMMIT")
                    return
                conn.execute("COMMIT")
                wait = oldest + self._window - now
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise self._unavailable(exc) from exc
            finally:
                conn.close()
            self._sleep(max(wait, 0.001))


class RateLimiterRegistry:
    """Per-source :class:`RateLimiter` singletons, built lazily.

    Each source name (``"tickflow"``, ``"tdx"``, ``"nanhua"``, ...) maps to at
    most one limiter, constructed on first :meth:`get` from a factory supplied via
    :meth:`register`. All consumers sharing one registry instance share each
    source's limiter — matching a per-API-key cap. Instantiable so tests can
    isolate from the process-wide singleton (:func:`get_rate_limiter_registry`).

    The registry is typed on the :class:`RateLimiter` protocol (an ``acquire()``
    method), not any concrete class, so it holds whatever limiter shape a backend
    needs. First ``get`` wins: a source's factory is read once and the resulting
    limiter frozen on the registry, so the cap is whatever the factory returned at
    first use (typically a value read from settings at that moment).
    """

    def __init__(self) -> None:
        self._limiters: dict[str, RateLimiter] = {}
        self._factories: dict[str, Callable[[], RateLimiter]] = {}
        self._lock = threading.Lock()

    def register(self, source: str, factory: Callable[[], RateLimiter]) -> None:
        """Register the factory that builds *source*'s limiter on first lookup.

        Re-registering replaces the factory but does NOT rebuild a limiter already
        built for that source (first ``get`` wins); call before first use.
        """
        with self._lock:
            self._factories[source] = factory

    def get(self, source: str) -> RateLimiter | None:
        """The shared limiter for *source*, built lazily, or ``None`` if unregistered."""
        limiter = self._limiters.get(source)
        if limiter is not None:
            return limiter
        with self._lock:
            if source in self._limiters:  # another thread won the race
                return self._limiters[source]
            factory = self._factories.get(source)
            if factory is None:
                return None
            limiter = factory()
            self._limiters[source] = limiter
            return limiter


def _tickflow_factory() -> SharedSlidingWindowRateLimiter:
    """Build the tickflow limiter from settings (called lazily on first lookup).

    Shared across processes: the cap is per API key, and every process on the host
    (web workers, the scheduler) spends the same key.
    """
    from app.core.config import get_settings

    settings = get_settings()
    return SharedSlidingWindowRateLimiter(
        settings.rate_limit_db_path, settings.screening_fetch_rate_limit_per_min, source="tickflow"
    )


#: Process-wide registry; every screening/scan provider shares it by default.
_default_registry = RateLimiterRegistry()
_default_registry.register("tickflow", _tickflow_factory)


def get_rate_limiter_registry() -> RateLimiterRegistry:
    """The process-wide registry, shared by all providers by default."""
    return _default_registry


def get_rate_limiter(source: str) -> RateLimiter | None:
    """Look up *source* in the process-wide registry (``None`` if unregistered)."""
    return _default_registry.get(source)


def get_tickflow_rate_limiter() -> SharedSlidingWindowRateLimiter:
    """The shared tickflow limiter (concrete) — the one backend registered today."""
    limiter = _default_registry.get("tickflow")
    assert isinstance(limiter, SharedSlidingWindowRateLimiter)  # tickflow factory builds this type
    return limiter
