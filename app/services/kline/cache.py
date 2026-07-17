"""Persistent disk cache for backend K-line DataFrames.

A whole-value, TTL-invalidated cache keyed by
``(source, market, code, freq, adjust)``. Each fetched DataFrame is stored as a
single opaque pickle blob (OHLCV **plus** ``df.attrs``) with a ``fetched_at``
timestamp. There is no row-level incremental append, no adjust reconciliation
and no window matching: an entry is either fresh (served as-is, optionally
sliced) or a miss (refetched and overwritten wholesale).

The storage backend is abstracted behind :class:`CacheStore`; this module ships
exactly one implementation, :class:`SQLiteStore`, persisting to a dedicated
SQLite database separate from the main application DB.

Design notes (see ``openspec/changes/add-kline-disk-cache/design.md``):

* pickle is used because it preserves ``df.attrs`` for free and is ~20-50x
  faster than parquet for numeric OHLCV frames. Its version fragility is
  absorbed by "deserialize failure -> treat as miss -> refetch" under the TTL.
* ``code`` is stored verbatim and never case-folded: nanhua futures codes are
  case-sensitive (dated contracts lowercase, synthetic indices uppercase).
* Concurrent misses on the same key are coalesced via per-key single-flight so a
  cold cache under a screening burst issues at most one backend fetch per key.
"""

from __future__ import annotations

import pickle
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

import pandas as pd
import structlog

from app.services.kline.contract import validate_ohlcv
from app.services.kline.session import is_trading, next_session_open

logger = structlog.get_logger(__name__)

#: Default SLOW-tier time-to-live for a cached entry, in seconds (~7 days).
DEFAULT_TTL_SECONDS: float = 7 * 24 * 60 * 60

#: Default FAST-tier time-to-live when fetched outside the trading session (6h).
DEFAULT_OFFSESSION_TTL_SECONDS: float = 6 * 60 * 60

#: Default SLOW-tier in-session TTL used when the cache is opted into
#: session-aware SLOW freshness (5 min). With it set, SLOW tiers (``2h``/``1d``/
#: ``1w``/``1M``) refresh like the FAST tier — a fixed short life in-session and
#: the off-session TTL otherwise — instead of the flat multi-day TTL. Off-session
#: SLOW reuses the FAST off-session TTL.
DEFAULT_SLOW_INSESSION_TTL_SECONDS: float = 5 * 60

#: FAST intraday frequencies: freshness tracks the bar cadence and the session.
#: The mapping is freq -> bar period in seconds. Any frequency NOT listed here
#: (``2h``, ``1d``, ``1w``, ``1M``) is SLOW: a flat long TTL with no session cap.
_FAST_PERIOD_SECONDS: dict[str, float] = {
    "1m": 60.0,
    "5m": 300.0,
    "15m": 900.0,
    "30m": 1800.0,
    "60m": 3600.0,
}

#: Margin shaved off an in-session FAST TTL so two reads more than one bar apart
#: always cross the expiry (never skip a whole closed bar).
_FAST_MARGIN_SECONDS: float = 30.0


@dataclass(frozen=True)
class CacheKey:
    """Identity of a cached DataFrame.

    ``code`` is used verbatim (never case-normalized). ``market`` may be ``None``
    for the default (non-futures) routing; the store coerces it to an empty
    string so it participates in the composite primary key.
    """

    source: str
    market: str | None
    code: str
    freq: str
    adjust: str


@dataclass(frozen=True)
class StoredEntry:
    """A stored value plus its metadata.

    ``fetched_at`` is retained as the write anchor (and merge TTL anchor);
    ``expires_at`` is the per-entry freshness deadline computed at write time
    from the key's frequency and the session state. An entry is fresh while
    ``now <= expires_at``. A legacy row written before this field existed is
    surfaced with ``expires_at`` of ``0.0`` and so reads as expired.
    """

    payload: bytes
    fetched_at: float
    bars: int
    expires_at: float


# --------------------------------------------------------------------------- #
# Serialization
# --------------------------------------------------------------------------- #


def serialize(df: pd.DataFrame) -> bytes:
    """Serialize *df* (including ``df.attrs``) to bytes via pickle protocol 5."""
    return pickle.dumps(df, protocol=5)


def deserialize(blob: bytes) -> pd.DataFrame:
    """Inverse of :func:`serialize`. Raises on any incompatible/corrupt blob."""
    return pickle.loads(blob)


def clean_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize and scrub *df* so the stored value is clean and plottable.

    Reuses the canonical OHLCV contract and the same scrubbing the payload
    builder applies at the source: collapse duplicate timestamps (keep the
    last), sort by time, and drop bars with NaN OHLC. ``df.attrs`` is preserved.
    """
    attrs = dict(df.attrs)
    out = validate_ohlcv(df)
    # Strictly-increasing unique time axis (nanhua intraday futures occasionally
    # emit a duplicate timestamp).
    out = out[~out.index.duplicated(keep="last")].sort_index()
    # A bar with a missing OHLC value is not a displayable candle.
    out = out.dropna(subset=["open", "high", "low", "close"])
    out.attrs = attrs
    return out


def _slice(df: pd.DataFrame, start: str | None, bars: int | None) -> pd.DataFrame:
    """Return *df* sliced to *start*/*bars*, preserving ``df.attrs``.

    ``start`` keeps rows at/after the timestamp; ``bars`` keeps the last N rows.
    A request for more than is cached returns what is available (no refetch).
    pandas attrs propagation across slicing is best-effort, so re-attach.
    """
    out = df
    if start is not None:
        out = out[out.index >= pd.Timestamp(start)]
    if bars is not None and len(out) > bars:
        out = out.iloc[-bars:]
    if out is not df:
        out = out.copy()
        out.attrs = dict(df.attrs)
    return out


# --------------------------------------------------------------------------- #
# Storage abstraction
# --------------------------------------------------------------------------- #


class CacheStore(Protocol):
    """Pluggable storage backend for opaque cache values.

    ``get_many`` and ``purge`` are first-class methods (not helpers built on
    ``get``) because batch read and bulk purge differ sharply per backend and
    are hot operations for this cache.
    """

    def get(self, key: CacheKey) -> StoredEntry | None: ...

    def get_many(self, keys: Iterable[CacheKey]) -> dict[CacheKey, StoredEntry]: ...

    def put(self, key: CacheKey, entry: StoredEntry) -> None: ...

    def delete(self, key: CacheKey) -> None: ...

    def purge(self, now: float) -> int: ...

    def close(self) -> None: ...


_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS kline_cache (
    source     TEXT NOT NULL,
    market     TEXT NOT NULL,
    code       TEXT NOT NULL,
    freq       TEXT NOT NULL,
    adjust     TEXT NOT NULL,
    bars       INTEGER NOT NULL,
    fetched_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    payload    BLOB NOT NULL,
    PRIMARY KEY (source, market, code, freq, adjust)
)
"""
_CREATE_INDEX = "CREATE INDEX IF NOT EXISTS ix_kline_cache_expires_at ON kline_cache(expires_at)"

#: Max keys per batched row-value IN read (5 bound params each, kept well under
#: SQLite's per-statement parameter limit).
_BATCH_READ_KEYS = 500


class SQLiteStore:
    """SQLite-backed :class:`CacheStore` (WAL, one row per key, BLOB payload).

    A single connection is shared across worker threads (``check_same_thread`` is
    off) and guarded by a lock; SQLite operations here are short and the lock
    contention is negligible next to the network latency the cache eliminates.
    """

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self._conn.execute(_CREATE_TABLE)
        self._migrate()
        self._conn.execute(_CREATE_INDEX)
        self._conn.commit()

    def _migrate(self) -> None:
        """Add the ``expires_at`` column to a pre-existing (older) cache file.

        ``ALTER TABLE ... ADD COLUMN`` can only add a nullable column to a
        populated table; legacy rows therefore carry ``NULL``, which :meth:`get`
        surfaces as ``expires_at=0.0`` (always expired -> refetched, self-healing
        onto the new policy).
        """
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(kline_cache)")}
        if "expires_at" not in cols:
            self._conn.execute("ALTER TABLE kline_cache ADD COLUMN expires_at REAL")

    @staticmethod
    def _key_row(key: CacheKey) -> tuple[str, str, str, str, str]:
        # market=None is coerced to "" so it participates in the composite PK
        # (a NULL primary-key column would allow duplicate rows in SQLite).
        return (key.source, key.market or "", key.code, key.freq, key.adjust)

    def get(self, key: CacheKey) -> StoredEntry | None:
        with self._lock:
            cur = self._conn.execute(
                "SELECT bars, fetched_at, expires_at, payload FROM kline_cache "
                "WHERE source=? AND market=? AND code=? AND freq=? AND adjust=?",
                self._key_row(key),
            )
            row = cur.fetchone()
        if row is None:
            return None
        bars, fetched_at, expires_at, payload = row
        return StoredEntry(
            payload=payload, fetched_at=fetched_at, bars=bars, expires_at=expires_at or 0.0
        )

    def get_many(self, keys: Iterable[CacheKey]) -> dict[CacheKey, StoredEntry]:
        # Map each composite key-row back to its CacheKey so returned rows
        # (where market="" stands for None) resolve to the caller's exact key.
        by_row = {self._key_row(key): key for key in keys}
        out: dict[CacheKey, StoredEntry] = {}
        rows = list(by_row)
        # Batch the read with a single row-value IN per chunk instead of one
        # SELECT per key, and release the lock between chunks so a large batch
        # does not block unrelated single-key callers for its whole duration.
        # Chunk well under SQLite's bound-parameter limit (5 params per key).
        for start in range(0, len(rows), _BATCH_READ_KEYS):
            chunk = rows[start : start + _BATCH_READ_KEYS]
            placeholders = ",".join(["(?,?,?,?,?)"] * len(chunk))
            sql = (
                "SELECT source, market, code, freq, adjust, bars, fetched_at, expires_at, payload "
                "FROM kline_cache WHERE (source, market, code, freq, adjust) "
                f"IN (VALUES {placeholders})"
            )
            params = [value for row in chunk for value in row]
            with self._lock:
                fetched = self._conn.execute(sql, params).fetchall()
            for source, market, code, freq, adjust, bars, fetched_at, expires_at, payload in fetched:
                key = by_row.get((source, market, code, freq, adjust))
                if key is not None:
                    out[key] = StoredEntry(
                        payload=payload,
                        fetched_at=fetched_at,
                        bars=bars,
                        expires_at=expires_at or 0.0,
                    )
        return out

    def put(self, key: CacheKey, entry: StoredEntry) -> None:
        source, market, code, freq, adjust = self._key_row(key)
        with self._lock:
            self._conn.execute(
                "INSERT INTO kline_cache "
                "(source, market, code, freq, adjust, bars, fetched_at, expires_at, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(source, market, code, freq, adjust) DO UPDATE SET "
                "bars=excluded.bars, fetched_at=excluded.fetched_at, "
                "expires_at=excluded.expires_at, payload=excluded.payload",
                (
                    source,
                    market,
                    code,
                    freq,
                    adjust,
                    entry.bars,
                    entry.fetched_at,
                    entry.expires_at,
                    entry.payload,
                ),
            )
            self._conn.commit()

    def delete(self, key: CacheKey) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM kline_cache "
                "WHERE source=? AND market=? AND code=? AND freq=? AND adjust=?",
                self._key_row(key),
            )
            self._conn.commit()

    def purge(self, now: float) -> int:
        # Drop entries whose per-entry deadline has passed; legacy rows with a
        # NULL expires_at (pre-migration) are also reclaimed here.
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM kline_cache WHERE expires_at IS NULL OR expires_at < ?",
                (now,),
            )
            self._conn.commit()
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()


# --------------------------------------------------------------------------- #
# Cache logic
# --------------------------------------------------------------------------- #


class KlineDiskCache:
    """Read-through disk cache with TTL invalidation and per-key single-flight."""

    def __init__(
        self,
        store: CacheStore,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        clock: Callable[[], float] = time.time,
        offsession_ttl_seconds: float = DEFAULT_OFFSESSION_TTL_SECONDS,
        slow_insession_ttl_seconds: float | None = None,
    ) -> None:
        self._store = store
        self._ttl = ttl_seconds
        self._offsession_ttl = offsession_ttl_seconds
        # When set, SLOW tiers become session-aware (fixed in-session TTL /
        # off-session TTL, capped to the next open) instead of the flat
        # ``ttl_seconds``. ``None`` keeps the legacy flat SLOW behavior.
        self._slow_insession_ttl = slow_insession_ttl_seconds
        self._clock = clock
        # Single-flight registry: key -> Event signalling the owning fetch is done.
        self._inflight: dict[CacheKey, threading.Event] = {}
        self._inflight_lock = threading.Lock()
        # Read-path hit/miss counters. Best-effort (unsynchronized increments):
        # callers snapshot deltas around a run rather than reading absolutes, so a
        # racy miss here or there does not distort the diagnostic picture.
        self.stats_hits = 0
        self.stats_misses = 0

    def _compute_expires_at(self, freq: str, fetched_at: float) -> float:
        """Freshness deadline for an entry of *freq* written at *fetched_at*.

        FAST intraday tiers (``1m``..``60m``) are session-aware: ``period-30s``
        in-session, the off-session TTL otherwise, and in both cases capped to
        the next session open so an off-hours life never leaks into the next
        trading session.

        SLOW tiers (``2h``+) get a flat long TTL with no cap by default. When
        ``slow_insession_ttl_seconds`` is configured they instead mirror the FAST
        tier: the fixed in-session TTL while trading, the off-session TTL
        otherwise, both capped to the next session open.
        """
        period = _FAST_PERIOD_SECONDS.get(freq)
        if period is None:  # SLOW tier (or any unknown freq).
            if self._slow_insession_ttl is None:
                return fetched_at + self._ttl  # legacy flat, uncapped
            ttl = self._slow_insession_ttl if is_trading(fetched_at) else self._offsession_ttl
            return min(fetched_at + ttl, next_session_open(fetched_at))
        if is_trading(fetched_at):
            ttl = period - _FAST_MARGIN_SECONDS
        else:
            ttl = self._offsession_ttl
        return min(fetched_at + ttl, next_session_open(fetched_at))

    def _fresh(self, entry: StoredEntry, now: float) -> bool:
        return now <= entry.expires_at

    def _load(self, entry: StoredEntry) -> pd.DataFrame | None:
        """Deserialize a stored entry, treating any failure as a miss (self-heal)."""
        try:
            return deserialize(entry.payload)
        except Exception:
            logger.debug("kline_cache.deserialize_failed", exc_info=True)
            return None

    def _store_df(self, key: CacheKey, df: pd.DataFrame, now: float) -> pd.DataFrame:
        cleaned = clean_ohlcv(df)
        self._store.put(
            key,
            StoredEntry(
                payload=serialize(cleaned),
                fetched_at=now,
                bars=len(cleaned),
                expires_at=self._compute_expires_at(key.freq, now),
            ),
        )
        return cleaned

    def get(
        self,
        key: CacheKey,
        fetch_one: Callable[[], pd.DataFrame | None],
        *,
        start: str | None = None,
        bars: int | None = None,
    ) -> pd.DataFrame | None:
        """Return the cached DataFrame for *key*, sliced to *start*/*bars*.

        On a fresh hit the stored value is served without calling *fetch_one*. On
        a miss/expired entry, *fetch_one* is invoked (under per-key single-flight),
        its result cleaned and stored, then returned. A request for a smaller
        window slices the cached value; a larger window returns what is cached.
        """
        now = self._clock()
        entry = self._store.get(key)
        if entry is not None and self._fresh(entry, now):
            df = self._load(entry)
            if df is not None:
                self.stats_hits += 1
                return _slice(df, start, bars)

        self.stats_misses += 1
        df = self._single_flight(key, fetch_one)
        if df is None:
            return None
        return _slice(df, start, bars)

    def _single_flight(
        self, key: CacheKey, fetch_one: Callable[[], pd.DataFrame | None]
    ) -> pd.DataFrame | None:
        """Fetch *key* such that concurrent callers issue at most one backend call."""
        with self._inflight_lock:
            event = self._inflight.get(key)
            owner = event is None
            if owner:
                event = threading.Event()
                self._inflight[key] = event

        if not owner:
            # Another thread is fetching this key; wait, then read its result.
            assert event is not None
            event.wait()
            entry = self._store.get(key)
            if entry is not None and self._fresh(entry, self._clock()):
                return self._load(entry)
            return None

        try:
            df = fetch_one()
            if df is None:
                return None
            return self._store_df(key, df, self._clock())
        finally:
            with self._inflight_lock:
                self._inflight.pop(key, None)
            assert event is not None
            event.set()

    def _claim(
        self, keys: list[CacheKey]
    ) -> tuple[dict[CacheKey, threading.Event], dict[CacheKey, threading.Event]]:
        """Split *keys* into ones this caller now owns and ones already in flight.

        Owned keys must be fetched and released by this caller; in-flight keys are
        being fetched by a concurrent caller and should instead be awaited via
        their event. Shares the single-flight registry with :meth:`_single_flight`.
        """
        owned: dict[CacheKey, threading.Event] = {}
        waited: dict[CacheKey, threading.Event] = {}
        with self._inflight_lock:
            for key in keys:
                event = self._inflight.get(key)
                if event is None:
                    owned[key] = self._inflight[key] = threading.Event()
                elif key not in owned:
                    waited[key] = event
        return owned, waited

    def _release(self, owned: dict[CacheKey, threading.Event]) -> None:
        """Drop ownership of *owned* keys and wake any waiters."""
        with self._inflight_lock:
            for key in owned:
                self._inflight.pop(key, None)
        for event in owned.values():
            event.set()

    def get_many(
        self,
        keys: list[CacheKey],
        fetch_missing: Callable[[list[CacheKey]], dict[CacheKey, pd.DataFrame | None]],
    ) -> dict[CacheKey, pd.DataFrame]:
        """Return fresh cached DataFrames for *keys*, fetching only the misses.

        Fresh hits are served from the store; missing/expired keys are fetched in
        a single *fetch_missing* call, cleaned, stored and merged in. Keys that
        resolve to no data are simply absent from the result. Misses are claimed
        under per-key single-flight, so concurrent batches overlapping on a key
        fetch it once and the other batch awaits that result.

        A fresh entry is served as-is regardless of its bar count. Sufficiency is
        the caller's concern (the indicator / screening layer skips a too-short
        frame), not the cache's: a fixed bar-count floor here would trap any code
        whose real history is shorter than it — weekly/monthly especially, but
        also recent listings — in a miss→refetch→write-back-same-short→miss loop,
        refetching data the backend simply does not have.
        """
        if not keys:
            return {}
        now = self._clock()
        result: dict[CacheKey, pd.DataFrame] = {}
        missing: list[CacheKey] = []

        entries = self._store.get_many(keys)
        for key in keys:
            entry = entries.get(key)
            if entry is not None and self._fresh(entry, now):
                df = self._load(entry)
                if df is not None:
                    result[key] = df
                    continue
            missing.append(key)

        self.stats_hits += len(keys) - len(missing)
        self.stats_misses += len(missing)
        if missing:
            owned, waited = self._claim(missing)
            if owned:
                try:
                    fetched = fetch_missing(list(owned))
                    store_now = self._clock()
                    for key in owned:
                        df = fetched.get(key)
                        if df is not None and not df.empty:
                            try:
                                result[key] = self._store_df(key, df, store_now)
                            except Exception:
                                # A frame that fails to normalize/scrub is unusable;
                                # skip it (an absent key reads as "no data").
                                logger.debug("kline_cache.store_failed", exc_info=True)
                finally:
                    self._release(owned)
            # Keys a concurrent caller is already fetching: await and read their
            # result rather than issuing a duplicate backend fetch.
            for key, event in waited.items():
                event.wait()
                entry = self._store.get(key)
                if entry is not None and self._fresh(entry, self._clock()):
                    df = self._load(entry)
                    if df is not None:
                        result[key] = df
        return result

    def merge(self, key: CacheKey, segment: pd.DataFrame | None) -> pd.DataFrame | None:
        """Compose a freshly-fetched *segment* onto the cached history for *key*.

        The new segment is concatenated with whatever is currently stored and the
        union becomes the key's new value. On any timestamp present in both the
        cached value and the incoming segment, the incoming bar wins. With no
        prior entry the segment becomes the stored value; an empty/``None``
        segment is a no-op that returns the current cached value (if any).

        Merging does **not** refresh the entry's TTL: the existing ``fetched_at``
        anchor is preserved so a continuous stream of incremental merges cannot
        indefinitely defer the TTL-driven wholesale refetch (which is what
        reconciles forward-adjust drift). A brand-new entry is anchored at now.
        Returns the composed, cleaned series.
        """
        entry = self._store.get(key)
        if segment is None or segment.empty:
            return self._load(entry) if entry is not None else None

        base = self._load(entry) if entry is not None else None
        if base is None:
            combined = segment
            fetched_at = self._clock()
        else:
            combined = pd.concat([base, segment])
            # Drop the older bar on any overlapping timestamp so the incoming
            # segment wins. Dedup *here*, while concat order still guarantees the
            # segment row is last, because clean_ohlcv's later sort is not stable
            # for tied timestamps and could otherwise flip the precedence.
            combined = combined[~combined.index.duplicated(keep="last")]
            # concat drops attrs when base/segment differ; prefer the newest fetch.
            combined.attrs = dict(segment.attrs) or dict(base.attrs)
            # Preserve the TTL anchor: a tail merge must not extend the life of
            # the (possibly stale) historical portion.
            fetched_at = entry.fetched_at
        return self._store_df(key, combined, fetched_at)

    def purge(self) -> int:
        """Remove all entries past their per-entry expiry. Returns the count removed."""
        return self._store.purge(self._clock())

    def stored_keys(self, keys: list[CacheKey]) -> set[CacheKey]:
        """Return the subset of *keys* that already have a stored entry.

        Existence is reported irrespective of freshness — an expired entry still
        counts as stored — so a caller can choose a cheap incremental tail merge
        over a full re-seed whenever *any* history is already on disk. Batched
        into one store read.
        """
        if not keys:
            return set()
        return set(self._store.get_many(keys))

    def close(self) -> None:
        self._store.close()


# --------------------------------------------------------------------------- #
# Factory
# --------------------------------------------------------------------------- #


def _build_store(store_type: str, db_path: str) -> CacheStore:
    if store_type == "sqlite":
        return SQLiteStore(db_path)
    raise ValueError(f"unsupported kline cache store '{store_type}'")


def cache_stats_snapshot(cache: Any) -> tuple[int, int]:
    """Capture the cumulative hit/miss counters to diff against later.

    Defensive (``getattr`` default 0) so a non-cache stub (e.g. tests faking
    ``get_kline_cache()``) does not crash the diagnostic. The cache is a
    process-wide singleton shared by every job, so the delta attributes one run's
    reads only when no other job read concurrently — best-effort by design.
    """
    return getattr(cache, "stats_hits", 0), getattr(cache, "stats_misses", 0)


def log_cache_stats(
    logger: Any, event: str, cache: Any, snapshot: tuple[int, int], **extra: Any
) -> None:
    """Emit a ``<event>`` line with the hit/miss delta since ``snapshot``."""
    hits0, misses0 = snapshot
    hits = getattr(cache, "stats_hits", 0) - hits0
    misses = getattr(cache, "stats_misses", 0) - misses0
    reads = hits + misses
    hit_rate = round(hits / reads * 100, 1) if reads else 0.0
    logger.info(
        event,
        reads=reads,
        cache_hits=hits,
        cache_misses=misses,
        hit_rate_pct=hit_rate,
        **extra,
    )


@lru_cache
def get_scheduler_kline_cache() -> KlineDiskCache | None:
    """Dedicated cache for the scheduler warm + scan jobs, or ``None`` if disabled.

    A SEPARATE SQLite file from the screening cache. The ``cache_a_share_klines``
    warm job populates it and the ``ma_proximity_scan`` / ``trend_streak_scan``
    jobs read it, so the background sweep is fully self-contained and never
    shares or evicts entries with the interactive screening cache (and it never
    disturbs the scheduler's warmed history). Flat long SLOW TTL so a warmed
    daily frame stays reusable across a scan cycle.
    """
    from app.core.config import get_settings

    settings = get_settings()
    if not settings.kline_cache_enabled:
        return None
    store = _build_store(settings.kline_cache_store, settings.kline_cache_scheduler_db_path)
    return KlineDiskCache(
        store,
        ttl_seconds=settings.kline_cache_ttl_seconds,
        offsession_ttl_seconds=settings.kline_cache_offsession_ttl_seconds,
    )


@lru_cache
def get_screening_kline_cache() -> KlineDiskCache | None:
    """Cache for the interactive screening pages, or ``None`` if disabled.

    A SEPARATE SQLite file from the scheduler cache so the pages never share or
    evict entries with the scheduler jobs. Its SLOW tiers are session-aware (a
    short in-session TTL, the off-session TTL otherwise) so the筛选 pages surface
    fresh daily data during the trading session.
    """
    from app.core.config import get_settings

    settings = get_settings()
    if not settings.kline_cache_enabled:
        return None
    store = _build_store(settings.kline_cache_store, settings.kline_cache_screening_db_path)
    return KlineDiskCache(
        store,
        ttl_seconds=settings.kline_cache_ttl_seconds,
        offsession_ttl_seconds=settings.kline_cache_offsession_ttl_seconds,
        slow_insession_ttl_seconds=settings.kline_cache_slow_insession_ttl_seconds,
    )
