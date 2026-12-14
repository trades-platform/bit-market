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
import math
import sqlite3
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from app.services.indicators_run_guard import RunAborted

logger = logging.getLogger(__name__)

#: Default sliding window (seconds). Most backends throttle per minute.
RATE_WINDOW_SECONDS = 60.0

#: Admission classes for shared cross-process rate limiting (design D8).
FOREGROUND_CLASS = "foreground"
BACKGROUND_SCAN_CLASS = "background_scan"

#: Requests/min reserved for foreground (charts/screening/strategies) traffic (design D8).
FOREGROUND_RESERVE = 40


def bootstrap_budget(finality_cap: int) -> int:
    """Bootstrap request budget before roster size N is known (design D8)."""
    if finality_cap < 1:
        raise ValueError("finality_cap must be >= 1")
    return 3 * (2 * finality_cap + 2) + 5


def scan_budget_addition(
    roster_size: int,
    retry_rounds: int,
    *,
    chunk_size: int = 50,
) -> int:
    """Additional request budget granted once roster size ``N`` is published (design D8)."""
    if roster_size < 0 or retry_rounds < 0 or chunk_size < 1:
        raise ValueError("invalid scan budget parameters")
    chunks = math.ceil(roster_size / chunk_size) if roster_size > 0 else 0
    return math.ceil(1.5 * chunks * (1 + retry_rounds)) + 5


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


class AdmissionBudgetExceeded(RuntimeError):
    """A background scan attempt exhausted its per-run request budget (design D8)."""


class BudgetAlreadyUpgradedError(RuntimeError):
    """Raised when ``upgrade_budget`` is called more than once for a ``run_key`` (design D8)."""


class SharedSlidingWindowRateLimiter:
    """Cross-process block-and-admit limiter backed by SQLite.

    One table of admission timestamps per ``source`` (with ``klass`` distinguishing
    ``foreground`` from ``background_scan``) plus a ``run_budgets`` table tracking
    per-attempt scan request budgets. ``acquire()`` / ``acquire_scoped()`` take
    SQLite's write lock (``BEGIN IMMEDIATE``), prune entries older than the window,
    and atomically verify total window cap, class reserve, per-run budget, and
    caller ``RunGuard`` before admitting. Timestamps are wall-clock (``time.time``)
    because a monotonic clock is not comparable between processes.

    Any SQLite failure (unopenable path, lock timeout, corrupt file) raises
    :class:`RateLimitUnavailable`; there is deliberately no local fallback.
    """

    _SCHEMA = (
        (
            "CREATE TABLE IF NOT EXISTS admissions ("
            "source TEXT NOT NULL, "
            "ts REAL NOT NULL, "
            "klass TEXT NOT NULL DEFAULT 'foreground', "
            "token TEXT NOT NULL DEFAULT ''"
            ")"
        ),
        "CREATE INDEX IF NOT EXISTS admissions_source_ts ON admissions (source, ts)",
        (
            "CREATE TABLE IF NOT EXISTS run_budgets ("
            "run_key TEXT PRIMARY KEY, "
            "budget INTEGER NOT NULL, "
            "used INTEGER NOT NULL DEFAULT 0, "
            "upgraded INTEGER NOT NULL DEFAULT 0, "
            "updated_at REAL NOT NULL"
            ")"
        ),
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
        self._uses_default_sleep = _sleep is time.sleep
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

    def _connect(self, *, timeout: float | None = None) -> sqlite3.Connection:
        eff_timeout = self._busy_timeout if timeout is None else max(0.001, min(self._busy_timeout, timeout))
        if not self._initialised:
            with self._init_lock:
                if not self._initialised:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    self._initialise(timeout=eff_timeout)
                    self._initialised = True
        conn = sqlite3.connect(self._path, timeout=eff_timeout, isolation_level=None)
        try:
            conn.execute(f"PRAGMA busy_timeout = {max(0, int(eff_timeout * 1000))}")
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    def _initialise(self, *, timeout: float | None = None) -> None:
        # Switching to WAL does not wait on the busy handler, so when several processes open
        # the store at once the pragma can fail with "database is locked" immediately. Retry
        # within the busy timeout instead of reporting a healthy store as unavailable.
        eff_timeout = self._busy_timeout if timeout is None else max(0.001, min(self._busy_timeout, timeout))
        deadline = time.monotonic() + eff_timeout
        while True:
            conn = sqlite3.connect(self._path, timeout=eff_timeout, isolation_level=None)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(f"PRAGMA busy_timeout = {max(0, int(eff_timeout * 1000))}")
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for statement in self._SCHEMA:
                        conn.execute(statement)
                    # Additive migrations for pre-existing rate-limit SQLite files.
                    cols = {row[1] for row in conn.execute("PRAGMA table_info(admissions)").fetchall()}
                    if "klass" not in cols:
                        conn.execute(
                            "ALTER TABLE admissions ADD COLUMN klass TEXT NOT NULL DEFAULT 'foreground'"
                        )
                    if "token" not in cols:
                        conn.execute(
                            "ALTER TABLE admissions ADD COLUMN token TEXT NOT NULL DEFAULT ''"
                        )
                    rb_cols = {row[1] for row in conn.execute("PRAGMA table_info(run_budgets)").fetchall()}
                    if "upgraded" not in rb_cols:
                        conn.execute(
                            "ALTER TABLE run_budgets ADD COLUMN upgraded INTEGER NOT NULL DEFAULT 0"
                        )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS admissions_source_klass_ts "
                        "ON admissions (source, klass, ts)"
                    )
                    conn.execute(
                        "CREATE UNIQUE INDEX IF NOT EXISTS admissions_token_uq "
                        "ON admissions (token) WHERE token <> ''"
                    )
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                return
            except sqlite3.OperationalError as exc:
                if ("locked" not in str(exc).lower() and "busy" not in str(exc).lower()) or (
                    time.monotonic() >= deadline
                ):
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

    def register_budget(self, run_key: str, budget: int, *, guard: Any | None = None) -> None:
        """Register (or update) a per-attempt request budget in ``run_budgets``."""
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
            raise ValueError("budget must be a non-negative integer")
        if guard is not None:
            guard.check()
            timeout = float(guard.remaining())
        else:
            timeout = None
        try:
            conn = self._connect(timeout=timeout)
        except (sqlite3.Error, OSError) as exc:
            if guard is not None:
                guard.check()
            raise self._unavailable(exc) from exc
        try:
            conn.execute("BEGIN IMMEDIATE")
            if guard is not None:
                guard.check()
            now = self._clock()
            conn.execute(
                "INSERT INTO run_budgets (run_key, budget, used, upgraded, updated_at) "
                "VALUES (?, ?, 0, 0, ?) "
                "ON CONFLICT(run_key) DO UPDATE SET "
                "budget = excluded.budget, updated_at = excluded.updated_at",
                (run_key, budget, now),
            )
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            if guard is not None:
                guard.check()
            raise self._unavailable(exc) from exc
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()

    def upgrade_budget(
        self, run_key: str, additional: int, *, guard: Any | None = None
    ) -> int:
        """Atomically set ``budget = used + additional`` in one ``BEGIN IMMEDIATE`` tx (D8)."""
        if isinstance(additional, bool) or not isinstance(additional, int) or additional < 0:
            raise ValueError("additional must be a non-negative integer")
        if guard is not None:
            guard.check()
            timeout = float(guard.remaining())
        else:
            timeout = None
        try:
            conn = self._connect(timeout=timeout)
        except (sqlite3.Error, OSError) as exc:
            if guard is not None:
                guard.check()
            raise self._unavailable(exc) from exc
        try:
            conn.execute("BEGIN IMMEDIATE")
            if guard is not None:
                guard.check()
            row = conn.execute(
                "SELECT used, upgraded FROM run_budgets WHERE run_key = ?", (run_key,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise KeyError(f"run_key {run_key!r} not registered in run_budgets")
            used, upgraded = int(row[0]), int(row[1])
            if upgraded:
                conn.execute("ROLLBACK")
                raise BudgetAlreadyUpgradedError(
                    f"budget for run_key {run_key!r} was already upgraded"
                )
            new_budget = used + additional
            cur = conn.execute(
                "UPDATE run_budgets SET budget = ?, upgraded = 1, updated_at = ? "
                "WHERE run_key = ? AND upgraded = 0",
                (new_budget, self._clock(), run_key),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                raise BudgetAlreadyUpgradedError(
                    f"budget for run_key {run_key!r} was already upgraded"
                )
            conn.execute("COMMIT")
            return new_budget
        except (KeyError, BudgetAlreadyUpgradedError):
            raise
        except sqlite3.Error as exc:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            if guard is not None:
                guard.check()
            raise self._unavailable(exc) from exc
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()

    def get_budget(self, run_key: str) -> tuple[int, int] | None:
        """Return ``(used, budget)`` for ``run_key``, or ``None`` if absent."""
        try:
            conn = self._connect()
        except (sqlite3.Error, OSError) as exc:
            raise self._unavailable(exc) from exc
        try:
            row = conn.execute(
                "SELECT used, budget FROM run_budgets WHERE run_key = ?", (run_key,)
            ).fetchone()
            return (int(row[0]), int(row[1])) if row is not None else None
        except sqlite3.Error as exc:
            raise self._unavailable(exc) from exc
        finally:
            conn.close()

    def acquire(self) -> None:
        """Block until admitted through the shared window (foreground class); raise if unavailable."""
        while True:
            try:
                conn = self._connect()
            except (sqlite3.Error, OSError) as exc:
                raise self._unavailable(exc) from exc
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = self._clock()
                conn.execute(
                    "DELETE FROM admissions WHERE source = ? AND ts <= ?",
                    (self._source, now - self._window),
                )
                count, oldest = conn.execute(
                    "SELECT COUNT(*), MIN(ts) FROM admissions WHERE source = ?",
                    (self._source,),
                ).fetchone()
                if count < self._max:
                    conn.execute(
                        "INSERT INTO admissions (source, ts, klass) VALUES (?, ?, ?)",
                        (self._source, now, FOREGROUND_CLASS),
                    )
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

    def acquire_scoped(
        self,
        klass: str,
        run_key: str,
        guard: Any,
        *,
        foreground_reserve: int = FOREGROUND_RESERVE,
    ) -> None:
        """Atomically admit one scoped request checking total cap, class cap, run budget & guard (D8).

        Connection ``timeout`` / ``busy_timeout`` and quota waits are all bounded
        by ``guard.remaining()``. Raises :class:`AdmissionBudgetExceeded` when the
        run budget is exhausted, :class:`RunAborted` (from ``guard.check()``) when
        cancelled/expired, and :class:`RateLimitUnavailable` on store failures.
        """
        bg_cap = max(0, self._max - foreground_reserve)
        lock_wait_started: float | None = None
        while True:
            guard.check()
            rem = float(guard.remaining())
            if rem <= 0.0:
                guard.check()
                raise RunAborted("timeout", "guard remaining time exhausted")

            busy_slice = min(rem, self._busy_timeout, 0.1)
            try:
                conn = self._connect(timeout=busy_slice)
            except sqlite3.OperationalError as exc:
                guard.check()
                msg = str(exc).lower()
                if "locked" in msg or "busy" in msg:
                    now_m = time.monotonic()
                    if lock_wait_started is None:
                        lock_wait_started = now_m
                    if now_m - lock_wait_started < self._busy_timeout:
                        wait_cancel = getattr(guard, "wait_cancel", None)
                        step = min(0.01, max(0.0, float(guard.remaining())))
                        if self._uses_default_sleep and callable(wait_cancel):
                            wait_cancel(step)
                        else:
                            self._sleep(step)
                        continue
                raise self._unavailable(exc) from exc
            except (sqlite3.Error, OSError) as exc:
                guard.check()
                raise self._unavailable(exc) from exc
            committing = False
            attempt_token: str | None = None
            try:
                conn.execute("BEGIN IMMEDIATE")
                lock_wait_started = None
                now = self._clock()
                conn.execute(
                    "DELETE FROM admissions WHERE source = ? AND ts <= ?",
                    (self._source, now - self._window),
                )
                # Re-verify guard under the write lock before committing admission.
                guard.check()

                brow = conn.execute(
                    "SELECT budget, used FROM run_budgets WHERE run_key = ?",
                    (run_key,),
                ).fetchone()
                if brow is None:
                    conn.execute("ROLLBACK")
                    raise AdmissionBudgetExceeded(f"no budget registered for run_key {run_key!r}")
                budget, used = int(brow[0]), int(brow[1])
                if used >= budget:
                    conn.execute("ROLLBACK")
                    raise AdmissionBudgetExceeded(
                        f"request budget exhausted for {run_key!r} ({used}/{budget})"
                    )

                total_count, total_oldest = conn.execute(
                    "SELECT COUNT(*), MIN(ts) FROM admissions WHERE source = ?",
                    (self._source,),
                ).fetchone()
                bg_count = 0
                bg_oldest = None
                if klass == BACKGROUND_SCAN_CLASS:
                    bg_count, bg_oldest = conn.execute(
                        "SELECT COUNT(*), MIN(ts) FROM admissions "
                        "WHERE source = ? AND klass = ?",
                        (self._source, BACKGROUND_SCAN_CLASS),
                    ).fetchone()

                total_ok = total_count < self._max
                class_ok = klass != BACKGROUND_SCAN_CLASS or bg_count < bg_cap
                if total_ok and class_ok:
                    # Re-check guard immediately BEFORE spending quota/budget and
                    # fence native SQLite execution (including COMMIT and any
                    # commit-time virtual-table/index sync hooks) with a 1-opcode
                    # progress handler. Do NOT skip when in_transaction is False:
                    # FTS5/vtab xSync runs with in_transaction=False before durability;
                    # post-interrupt durability is verified explicitly via the unique
                    # per-attempt token written in this atomic transaction.
                    guard.check()

                    def _progress_guard() -> int:
                        if getattr(guard, "is_cancelled", False):
                            return 1
                        try:
                            if float(guard.remaining()) <= 0.0:
                                return 1
                        except Exception:  # noqa: BLE001
                            return 1
                        return 0

                    attempt_token = uuid.uuid4().hex
                    conn.set_progress_handler(_progress_guard, 1)
                    try:
                        conn.execute(
                            "INSERT INTO admissions (source, ts, klass, token) "
                            "VALUES (?, ?, ?, ?)",
                            (self._source, now, klass, attempt_token),
                        )
                        conn.execute(
                            "UPDATE run_budgets SET used = used + 1, updated_at = ? WHERE run_key = ?",
                            (now, run_key),
                        )
                        guard.check()
                        committing = True
                        conn.execute("COMMIT")
                        committing = False
                    finally:
                        conn.set_progress_handler(None, 0)
                    return

                conn.execute("COMMIT")
                wait_total = (
                    (float(total_oldest) + self._window - now)
                    if (not total_ok and total_oldest is not None)
                    else 0.0
                )
                wait_class = (
                    (float(bg_oldest) + self._window - now)
                    if (not class_ok and bg_oldest is not None)
                    else 0.0
                )
                if not class_ok and bg_cap == 0:
                    # Background quota is zero; sleep bounded by remaining until guard aborts.
                    wait = self._window
                else:
                    wait = max(wait_total, wait_class, 0.001)
            except AdmissionBudgetExceeded:
                raise
            except sqlite3.OperationalError as exc:
                conn.set_progress_handler(None, 0)
                msg = str(exc).lower()
                if committing and not conn.in_transaction and "interrupted" in msg:
                    # Verify durability strictly by our unique per-attempt token
                    # (never rowid/ts/used, which another writer could alias).
                    persisted = False
                    if attempt_token is not None:
                        try:
                            persisted = (
                                conn.execute(
                                    "SELECT 1 FROM admissions WHERE token = ? AND token <> ''",
                                    (attempt_token,),
                                ).fetchone()
                                is not None
                            )
                        except sqlite3.Error:
                            persisted = False
                    if persisted:
                        return
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                guard.check()
                if "interrupted" in msg:
                    if getattr(guard, "is_cancelled", False) or float(guard.remaining()) <= 0.0:
                        raise RunAborted(
                            "cancelled", "SQLite commit interrupted by RunGuard"
                        ) from exc
                    raise self._unavailable(exc) from exc
                if "locked" in msg or "busy" in msg:
                    now_m = time.monotonic()
                    if lock_wait_started is None:
                        lock_wait_started = now_m
                    if now_m - lock_wait_started < self._busy_timeout:
                        wait_cancel = getattr(guard, "wait_cancel", None)
                        step = min(0.01, max(0.0, float(guard.remaining())))
                        if self._uses_default_sleep and callable(wait_cancel):
                            wait_cancel(step)
                        else:
                            self._sleep(step)
                        continue
                raise self._unavailable(exc) from exc
            except sqlite3.Error as exc:
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                guard.check()
                raise self._unavailable(exc) from exc
            except BaseException:
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            finally:
                conn.close()

            guard.check()
            rem_after = float(guard.remaining())
            if rem_after <= 0.0:
                guard.check()
                raise RunAborted("timeout", "guard remaining time exhausted")
            sleep_for = min(wait, max(0.0, rem_after))
            if sleep_for > 0.0:
                wait_cancel = getattr(guard, "wait_cancel", None)
                if self._uses_default_sleep and callable(wait_cancel):
                    wait_cancel(sleep_for)
                else:
                    self._sleep(sleep_for)


class ScopedLimiter:
    """``RateLimiter`` adapter binding a shared limiter to a background scan run (D8)."""

    def __init__(
        self,
        limiter: SharedSlidingWindowRateLimiter,
        *,
        run_key: str,
        guard: Any,
        klass: str = BACKGROUND_SCAN_CLASS,
        foreground_reserve: int = FOREGROUND_RESERVE,
        transport: Any | None = None,
    ) -> None:
        self._limiter = limiter
        self._run_key = run_key
        self._guard = guard
        self._klass = klass
        self._foreground_reserve = foreground_reserve
        self._transport = transport

    @property
    def limiter(self) -> SharedSlidingWindowRateLimiter:
        return self._limiter

    @property
    def run_key(self) -> str:
        return self._run_key

    @property
    def guard(self) -> Any:
        return self._guard

    @property
    def klass(self) -> str:
        return self._klass

    @property
    def transport(self) -> Any | None:
        return self._transport

    def acquire(self) -> None:
        self._limiter.acquire_scoped(
            self._klass,
            self._run_key,
            self._guard,
            foreground_reserve=self._foreground_reserve,
        )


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
