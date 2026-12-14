"""Pure computation, venue registry, trading calendar, and finality logic for
daily indicator snapshots (openspec ``daily-indicator-snapshots`` D3-D7, D10).

This module performs NO database I/O and NO network I/O. It computes ONLY the
five direct per-instrument strength indicators (``slope20``, ``slope26``,
``eff25``, ``rsrs_z40``, ``rsrs_z120``) by calling the registered momentum
scorers directly (``app/services/strategy/momentum/scorers.py`` is never
modified). It never computes, stores, or exposes ``rsrs_beta``, ``rsrs_r2``,
cross-sectional z-scores, composite scores, or ranks.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from app.services.screening.screeners.rsrs_momentum import has_flat_window
from app.services.strategy.momentum.bars import Bars
from app.services.strategy.momentum.scorers import (
    efficiency_score,
    log_slope_score,
    rsrs_momentum_score,
)

#: Current indicator calculator schema/formula version.
CALC_VERSION = 1

#: CN (SSE/SZSE) venue timing & finality constants (design D5).
SETTLE_AT = time(15, 30)
RECONCILE_GAP_S = 600
VERIFY_AT = time(18, 0)
FINALITY_VOLUME_RATIO = 0.3

#: Row finality levels (fresh rows only; stale rows are always 0 and never provisional).
FINALITY_PROVISIONAL = 0
FINALITY_RECONCILED = 1
FINALITY_VERIFIED = 2

#: Frame cleaning and panel chunking bounds (design D6 / D7).
MAX_FRAME_ROWS = 1000
CLEAN_TAIL_BARS = 160
GAP_LOOKBACK_BARS = 140
GAP_CALENDAR_DAYS = 15
PANEL_CHUNK_SIZE = 512

#: Calendar expiry warning threshold (days remaining until ``covered_through``).
CALENDAR_EXPIRY_WARN_DAYS = 30

#: Required OHLCV columns for frame cleaning.
REQUIRED_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close", "volume")
FINGERPRINT_FIELDS: tuple[str, ...] = ("open", "high", "low", "close", "volume", "amount")

#: Verified (source, type) -> multiplier to normalize ``amount`` to RMB yuan (design D7).
#: Unverified sources (e.g. ``tdx`` fallback) are absent so ``amount_20d_med`` stays NULL.
VERIFIED_AMOUNT_UNIT_MULTIPLIERS: Mapping[tuple[str, str], float] = {
    ("tickflow", "cn_stock"): 1.0,
    ("tickflow", "etf"): 1.0,
}

_CALENDARS_DIR = Path(__file__).resolve().parent / "calendars"
_NOT_REAL_TYPES = (
    bool,
    np.bool_,
    complex,
    np.complexfloating,
    datetime,
    timedelta,
    np.datetime64,
    np.timedelta64,
)


class CalendarUnavailableError(RuntimeError):
    """Raised when a queried date falls outside the bundled calendar coverage."""


@dataclass(frozen=True)
class VenueSpec:
    """Venue configuration: trading clock, calendar, benchmarks, and roster rules."""

    name: str
    timezone: str
    settle_at: time
    verify_at: time
    reconcile_gap_s: int
    finality_volume_ratio: float
    calendar_file: str | None
    benchmarks: tuple[str, ...]
    supported_types: frozenset[str]
    enabled: bool
    etf_segments: Mapping[str, re.Pattern[str]] = field(default_factory=dict)
    cn_stock_floors: Mapping[str, int] = field(default_factory=dict)


#: Authoritative venue registry (v1 enables only ``cn``: SSE & SZSE).
VENUES: dict[str, VenueSpec] = {
    "cn": VenueSpec(
        name="cn",
        timezone="Asia/Shanghai",
        settle_at=SETTLE_AT,
        verify_at=VERIFY_AT,
        reconcile_gap_s=RECONCILE_GAP_S,
        finality_volume_ratio=FINALITY_VOLUME_RATIO,
        calendar_file="xshg_xshe.json",
        benchmarks=("510300.SH", "159919.SZ"),
        supported_types=frozenset({"cn_stock", "etf"}),
        enabled=True,
        etf_segments={
            "SSE": re.compile(r"^(51|52|56|58)\d{4}\.SH$"),
            "SZSE": re.compile(r"^159\d{3}\.SZ$"),
        },
        cn_stock_floors={"SSE": 2100, "SZSE": 2700},
    ),
    "hk": VenueSpec(
        name="hk",
        timezone="Asia/Hong_Kong",
        settle_at=time(16, 30),
        verify_at=time(19, 0),
        reconcile_gap_s=RECONCILE_GAP_S,
        finality_volume_ratio=FINALITY_VOLUME_RATIO,
        calendar_file=None,
        benchmarks=(),
        supported_types=frozenset({"hk_stock"}),
        enabled=False,
    ),
    "us": VenueSpec(
        name="us",
        timezone="America/New_York",
        settle_at=time(16, 30),
        verify_at=time(19, 0),
        reconcile_gap_s=RECONCILE_GAP_S,
        finality_volume_ratio=FINALITY_VOLUME_RATIO,
        calendar_file=None,
        benchmarks=(),
        supported_types=frozenset({"us_stock"}),
        enabled=False,
    ),
    "cn_futures": VenueSpec(
        name="cn_futures",
        timezone="Asia/Shanghai",
        settle_at=SETTLE_AT,
        verify_at=VERIFY_AT,
        reconcile_gap_s=RECONCILE_GAP_S,
        finality_volume_ratio=FINALITY_VOLUME_RATIO,
        calendar_file=None,
        benchmarks=(),
        supported_types=frozenset({"futures"}),
        enabled=False,
    ),
    "cn_sector": VenueSpec(
        name="cn_sector",
        timezone="Asia/Shanghai",
        settle_at=SETTLE_AT,
        verify_at=VERIFY_AT,
        reconcile_gap_s=RECONCILE_GAP_S,
        finality_volume_ratio=FINALITY_VOLUME_RATIO,
        calendar_file=None,
        benchmarks=(),
        supported_types=frozenset({"sector"}),
        enabled=False,
    ),
}


def get_venue(venue: str | VenueSpec) -> VenueSpec:
    if isinstance(venue, VenueSpec):
        return venue
    if venue not in VENUES:
        raise ValueError(f"unknown venue {venue!r}")
    return VENUES[venue]


def venue_for_type(instrument_type: str) -> VenueSpec | None:
    """Return the :class:`VenueSpec` owning ``instrument_type``, or ``None``."""
    for spec in VENUES.values():
        if instrument_type in spec.supported_types:
            return spec
    return None


def exchange_for_code(code: str) -> str | None:
    """Map a CN instrument suffix (``.SH``/``.SZ``/``.BJ``) to its exchange code."""
    if code.endswith(".SH"):
        return "SSE"
    if code.endswith(".SZ"):
        return "SZSE"
    if code.endswith(".BJ"):
        return "BSE"
    return None


def is_etf_code(code: str, *, venue: str | VenueSpec = "cn") -> bool:
    """Positive-segment ETF classification (design D4).

    Rejects LOFs and closed-end funds (e.g. ``50xxxx.SH``, ``16xxxx.SZ``) without
    relying on operator-editable instrument names.
    """
    if not isinstance(code, str):
        return False
    spec = get_venue(venue)
    return any(pattern.match(code) is not None for pattern in spec.etf_segments.values())


# ------------------------------------------------------------------- calendars


@dataclass(frozen=True)
class TradingCalendar:
    """Authoritative exchange trading-day calendar loaded from bundled JSON."""

    venue: str
    covered_from: date
    covered_through: date
    holidays: frozenset[date]

    def days_remaining(self, as_of: date) -> int:
        return (self.covered_through - as_of).days


@lru_cache(maxsize=16)
def _load_calendar_file(path_str: str) -> TradingCalendar:
    path = Path(path_str)
    if not path.is_file():
        raise CalendarUnavailableError(f"calendar file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        covered_through = date.fromisoformat(raw["covered_through"])
        covered_from = date.fromisoformat(raw.get("covered_from", "1990-01-01"))
        holidays = frozenset(date.fromisoformat(d) for d in raw["holidays"])
        venue_name = str(raw.get("venue", path.stem))
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise CalendarUnavailableError(f"invalid calendar file {path}: {exc}") from exc
    return TradingCalendar(
        venue=venue_name,
        covered_from=covered_from,
        covered_through=covered_through,
        holidays=holidays,
    )


def load_calendar(venue_or_path: str | Path | VenueSpec = "cn") -> TradingCalendar:
    """Load the trading calendar for a venue name, :class:`VenueSpec`, or JSON path."""
    if isinstance(venue_or_path, Path):
        return _load_calendar_file(str(venue_or_path.resolve()))
    if isinstance(venue_or_path, str) and venue_or_path.endswith(".json"):
        return _load_calendar_file(str(Path(venue_or_path).resolve()))
    spec = get_venue(venue_or_path)
    if not spec.calendar_file:
        raise CalendarUnavailableError(f"venue {spec.name!r} has no bundled calendar")
    return _load_calendar_file(str((_CALENDARS_DIR / spec.calendar_file).resolve()))


def is_trading_day(
    day: date,
    calendar: TradingCalendar | str | Path = "cn",
) -> bool:
    """Return ``True`` iff ``day`` is a trading day per the authoritative calendar.

    Weekends are always non-trading days. Raises :class:`CalendarUnavailableError`
    when ``day`` falls outside ``[covered_from, covered_through]``.
    """
    cal = calendar if isinstance(calendar, TradingCalendar) else load_calendar(calendar)
    if day > cal.covered_through or day < cal.covered_from:
        raise CalendarUnavailableError(
            f"date {day.isoformat()} is outside calendar coverage "
            f"[{cal.covered_from.isoformat()}, {cal.covered_through.isoformat()}]"
        )
    if day.weekday() >= 5:
        return False
    return day not in cal.holidays


def prev_trading_day(day: date, calendar: TradingCalendar) -> date:
    """Return the latest trading day strictly before ``day``."""
    cur = day - timedelta(days=1)
    while True:
        if is_trading_day(cur, calendar):
            return cur
        cur -= timedelta(days=1)


def next_trading_day(day: date, calendar: TradingCalendar) -> date:
    """Return the earliest trading day strictly after ``day``."""
    cur = day + timedelta(days=1)
    while True:
        if is_trading_day(cur, calendar):
            return cur
        cur += timedelta(days=1)


def _to_venue_local(dt: datetime, tz: ZoneInfo) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


@dataclass(frozen=True)
class DueSessionResult:
    """Outcome of :func:`due_session`."""

    status: Literal["due", "not_due", "non_session"]
    session_date: date | None
    window_start: datetime | None = None
    window_end: datetime | None = None


def due_session(
    venue: str | VenueSpec,
    now: datetime,
    manual: bool = False,
    *,
    calendar: TradingCalendar | None = None,
) -> DueSessionResult:
    """Determine whether a scan is due at ``now`` and its fixed target session ``T``.

    Rules (design D5):
    - Trading day ``D``: ``now < SETTLE_AT`` -> ``not_due``; ``now >= SETTLE_AT`` -> ``T = D``.
    - Non-trading day ``D``: scheduled (``manual=False``) -> ``non_session`` (date ``D``);
      manual (``manual=True``) -> ``T = prev_trading_day(D)``.
    - As-of window for ``T`` is ``[T SETTLE_AT, next_trading_day(T) 00:00:00)``;
      outside that half-open interval is ``not_due``.
    """
    spec = get_venue(venue)
    if not spec.enabled:
        raise ValueError(f"venue {spec.name!r} is not enabled")
    cal = calendar if calendar is not None else load_calendar(spec)
    tz = ZoneInfo(spec.timezone)
    local_now = _to_venue_local(now, tz)
    run_day = local_now.date()

    if is_trading_day(run_day, cal):
        settle_dt = datetime.combine(run_day, spec.settle_at, tzinfo=tz)
        if local_now < settle_dt:
            return DueSessionResult(status="not_due", session_date=None)
        target = run_day
    else:
        if not manual:
            return DueSessionResult(status="non_session", session_date=run_day)
        target = prev_trading_day(run_day, cal)

    next_td = next_trading_day(target, cal)
    window_start = datetime.combine(target, spec.settle_at, tzinfo=tz)
    window_end = datetime.combine(next_td, time(0, 0), tzinfo=tz)
    if not (window_start <= local_now < window_end):
        return DueSessionResult(status="not_due", session_date=None)
    return DueSessionResult(
        status="due",
        session_date=target,
        window_start=window_start,
        window_end=window_end,
    )


# ---------------------------------------------- fingerprints & row finality


def _canonical_bar_float(value: Any) -> str:
    if value is None:
        return "nan"
    if isinstance(value, (bool, np.bool_)):
        raise TypeError("bar field must be numeric, not bool")
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return "nan"
    if math.isnan(fv):
        return "nan"
    if fv == 0.0:
        fv = 0.0
    return repr(fv)


def bar_fingerprint(bar: Mapping[str, Any] | pd.Series) -> str:
    """Return the 16-hex-char SHA-256 fingerprint of a T bar's OHLCV + amount.

    Each field in ``(open, high, low, close, volume, amount)`` is canonicalized
    via ``repr(float)`` (any NaN/missing -> ``"nan"``, ``-0.0`` -> ``0.0``),
    joined with ``|``, and hashed with SHA-256 (design D2 / D5).
    """
    parts: list[str] = []
    for col in FINGERPRINT_FIELDS:
        val = bar.get(col, None) if isinstance(bar, (Mapping, pd.Series)) else getattr(bar, col, None)
        parts.append(_canonical_bar_float(val))
    payload = "|".join(parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class StoredFinality:
    """Minimal stored row finality evidence for :func:`next_finality`."""

    finality: int
    bar_fp: str | None
    read_at: datetime | None
    is_fresh: bool = True
    session_date: date | None = None


def _stored_attr(stored: Any, key: str, default: Any = None) -> Any:
    if isinstance(stored, Mapping):
        return stored.get(key, default)
    return getattr(stored, key, default)


def next_finality(
    stored: StoredFinality | Mapping[str, Any] | Any | None,
    new_fp: str | None,
    new_read_at: datetime,
    *,
    session_date: date | None = None,
    is_fresh: bool = True,
    venue: str | VenueSpec = "cn",
) -> int:
    """Compute the finality level achieved by a reading at ``new_read_at`` (design D5).

    Rules (fresh rows only; stale rows always return ``0``):
    - ``new_read_at >= VERIFY_AT`` (e.g. ``>= 18:00:00`` local on ``T``): returns ``2``
      (both first read and re-reads, regardless of fingerprint match).
    - ``new_read_at < VERIFY_AT``:
      - If ``stored`` is a fresh row/candidate with matching ``bar_fp`` and
        ``new_read_at - stored.read_at >= RECONCILE_GAP_S`` (600 s): returns ``1``.
      - Otherwise: returns ``0`` (provisional / unconfirmed).
    """
    if not is_fresh:
        return FINALITY_PROVISIONAL

    spec = get_venue(venue)
    tz = ZoneInfo(spec.timezone)
    local_new = _to_venue_local(new_read_at, tz)

    target_date = session_date
    if target_date is None and stored is not None:
        target_date = _stored_attr(stored, "session_date", None)
    if target_date is None:
        target_date = local_new.date()

    verify_dt = datetime.combine(target_date, spec.verify_at, tzinfo=tz)
    if local_new >= verify_dt:
        return FINALITY_VERIFIED

    if stored is None or new_fp is None:
        return FINALITY_PROVISIONAL

    if not bool(_stored_attr(stored, "is_fresh", True)):
        return FINALITY_PROVISIONAL

    stored_fp = _stored_attr(stored, "bar_fp", None)
    stored_read_at = _stored_attr(stored, "read_at", None)
    if stored_fp is None or stored_read_at is None or stored_fp != new_fp:
        return FINALITY_PROVISIONAL

    local_stored = _to_venue_local(stored_read_at, tz)
    elapsed_s = (local_new - local_stored).total_seconds()
    if elapsed_s >= spec.reconcile_gap_s:
        return FINALITY_RECONCILED
    return FINALITY_PROVISIONAL


# ------------------------------------------------ frame cleaning & classify


@dataclass(frozen=True)
class CleanFrameResult:
    """Cleaned OHLCV(+amount) frame and frame-level metadata."""

    valid: bool
    frame: pd.DataFrame | None
    bars_count: int = 0
    gapped: bool = False
    reason: str | None = None


def _coerce_numeric_series(series: Any, *, strict: bool) -> np.ndarray | None:
    """Convert a Series to float64 rejecting bool/complex/datetime/timedelta/non-numeric objects.

    When ``strict=True`` (required OHLCV columns), any non-null element that cannot
    be parsed as a real number (e.g. ``"abc"``, ``True``, ``1+2j``, ``datetime``)
    invalidates the column and returns ``None``. Existing ``NaN``/``None`` slots
    remain ``np.nan`` so tail-level validity checks decide per indicator.
    """
    if not isinstance(series, pd.Series):
        return None
    dtype = series.dtype
    if dtype.kind in ("b", "c", "m", "M") or isinstance(dtype, pd.DatetimeTZDtype):
        return None
    if (
        dtype == object
        or isinstance(dtype, pd.CategoricalDtype)
        or pd.api.types.is_string_dtype(dtype)
    ):
        obj_vals = series.astype(object)
        if any(isinstance(v, _NOT_REAL_TYPES) for v in obj_vals):
            return None
        try:
            coerced = pd.to_numeric(obj_vals, errors="coerce")
        except (TypeError, ValueError, OverflowError):
            return None
        if coerced.dtype.kind not in "iuf":
            return None
        if strict:
            orig_present = ~pd.isna(obj_vals).to_numpy(dtype=bool)
            coerced_missing = pd.isna(coerced).to_numpy(dtype=bool)
            if bool((orig_present & coerced_missing).any()):
                return None
        return coerced.to_numpy(dtype=float)

    if dtype.kind not in "iuf":
        return None
    try:
        return series.to_numpy(dtype=float)
    except (TypeError, ValueError, OverflowError):
        return None


def clean_frame(df: pd.DataFrame | None) -> CleanFrameResult:
    """Validate and normalize a raw daily OHLCV frame (design D6).

    Rejects duplicate column names, missing required columns, disallowed dtypes
    (bool/complex/datetime/timedelta/non-numeric objects), or frames exceeding
    ``MAX_FRAME_ROWS`` (1,000). Parses index to dates (dropping invalid dates),
    sorts ascending with duplicate dates keeping the last row, records
    ``bars_count``, keeps the last ``CLEAN_TAIL_BARS`` (160) rows, and flags
    ``gapped=True`` if any adjacent gap in the last ``min(bars_count, 140)``
    bars exceeds 15 calendar days.
    """
    if df is None or not isinstance(df, pd.DataFrame) or len(df) == 0:
        return CleanFrameResult(valid=False, frame=None, reason="empty")
    if df.columns.duplicated().any():
        return CleanFrameResult(valid=False, frame=None, reason="duplicate_columns")
    missing = [col for col in REQUIRED_COLUMNS if col not in df.columns]
    if missing:
        return CleanFrameResult(valid=False, frame=None, reason="missing_columns")
    if len(df) > MAX_FRAME_ROWS:
        return CleanFrameResult(valid=False, frame=None, reason="too_many_rows")

    numeric_cols: dict[str, np.ndarray] = {}
    for col in REQUIRED_COLUMNS:
        arr = _coerce_numeric_series(df[col], strict=True)
        if arr is None:
            return CleanFrameResult(valid=False, frame=None, reason=f"invalid_column:{col}")
        numeric_cols[col] = arr

    if "amount" in df.columns:
        amt = _coerce_numeric_series(df["amount"], strict=False)
        numeric_cols["amount"] = amt if amt is not None else np.full(len(df), np.nan, dtype=float)
    else:
        numeric_cols["amount"] = np.full(len(df), np.nan, dtype=float)

    # Parse index to normalized naive dates and drop invalid entries.
    # Reject numeric/bool indexes explicitly so RangeIndex(N) is never coerced
    # into 1970-01-01 nanoseconds.
    raw_index = df.index
    if pd.api.types.is_numeric_dtype(raw_index.dtype) or pd.api.types.is_bool_dtype(raw_index.dtype):
        return CleanFrameResult(valid=False, frame=None, reason="invalid_index")
    try:
        if isinstance(raw_index, pd.DatetimeIndex) and raw_index.tz is not None:
            parsed_index = raw_index.tz_localize(None).normalize()
        else:
            if raw_index.dtype == object:
                sanitized_index = [
                    pd.NaT if isinstance(v, (int, float, bool, np.number, np.bool_)) else v
                    for v in raw_index
                ]
                parsed_index = pd.to_datetime(pd.Index(sanitized_index), errors="coerce")
            else:
                parsed_index = pd.to_datetime(raw_index, errors="coerce")
            if isinstance(parsed_index, pd.DatetimeIndex) and parsed_index.tz is not None:
                parsed_index = parsed_index.tz_localize(None)
            parsed_index = pd.DatetimeIndex(parsed_index).normalize()
    except (TypeError, ValueError):
        return CleanFrameResult(valid=False, frame=None, reason="invalid_index")

    valid_dates = ~parsed_index.isna()
    if not bool(valid_dates.any()):
        return CleanFrameResult(valid=False, frame=None, reason="no_valid_dates")

    cleaned = pd.DataFrame(
        {k: v[valid_dates] for k, v in numeric_cols.items()},
        index=parsed_index[valid_dates],
    )
    # Stable sort ascending so duplicate dates preserve input order, then keep last.
    cleaned = cleaned.sort_index(kind="mergesort")
    cleaned = cleaned[~cleaned.index.duplicated(keep="last")]

    bars_count = len(cleaned)
    if bars_count == 0:
        return CleanFrameResult(valid=False, frame=None, reason="no_valid_dates")

    cleaned = cleaned.iloc[-CLEAN_TAIL_BARS:]
    gap_slice = cleaned.index[-min(bars_count, GAP_LOOKBACK_BARS) :]
    if len(gap_slice) >= 2:
        diffs = (gap_slice[1:] - gap_slice[:-1]).days
        gapped = bool((diffs > GAP_CALENDAR_DAYS).any())
    else:
        gapped = False

    return CleanFrameResult(
        valid=True,
        frame=cleaned,
        bars_count=bars_count,
        gapped=gapped,
        reason=None,
    )


@dataclass(frozen=True)
class ClassificationResult:
    """As-of freshness classification of a single instrument's frame."""

    status: Literal["fresh", "stale", "missing"]
    last_bar_date: date | None
    reason: str | None = None
    cleaned: CleanFrameResult | None = None


def classify(
    frame_or_cleaned: CleanFrameResult | pd.DataFrame | None,
    session_date: date,
) -> ClassificationResult:
    """Classify a frame as ``fresh``, ``stale``, or ``missing`` as of ``session_date``.

    Frames whose last bar is strictly after ``session_date`` are classified as
    ``missing`` (``reason="ahead"``) and are NEVER truncated (design D6).
    """
    cleaned = (
        frame_or_cleaned
        if isinstance(frame_or_cleaned, CleanFrameResult)
        else clean_frame(frame_or_cleaned)
    )
    if not cleaned.valid or cleaned.frame is None or len(cleaned.frame) == 0:
        return ClassificationResult(
            status="missing",
            last_bar_date=None,
            reason=cleaned.reason or "invalid_frame",
            cleaned=cleaned,
        )

    last_ts = cleaned.frame.index[-1]
    last_dt = last_ts.date()
    if last_dt > session_date:
        return ClassificationResult(
            status="missing",
            last_bar_date=last_dt,
            reason="ahead",
            cleaned=cleaned,
        )
    if last_dt < session_date:
        return ClassificationResult(
            status="stale",
            last_bar_date=last_dt,
            reason="stale_date",
            cleaned=cleaned,
        )

    last_row = cleaned.frame.iloc[-1]
    close_val = float(last_row["close"])
    vol_val = float(last_row["volume"])
    if np.isfinite(close_val) and close_val > 0 and np.isfinite(vol_val) and vol_val > 0:
        return ClassificationResult(
            status="fresh",
            last_bar_date=last_dt,
            reason=None,
            cleaned=cleaned,
        )
    return ClassificationResult(
        status="stale",
        last_bar_date=last_dt,
        reason="invalid_t_bar",
        cleaned=cleaned,
    )


# ------------------------------------------------------- publication gate


@dataclass(frozen=True)
class PublicationCheckResult:
    """Outcome of the two-read benchmark market publication gate (design D5)."""

    passed: bool
    reason: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)


def _bar_fields_equal(bar1: pd.Series, bar2: pd.Series) -> bool:
    return all(
        _canonical_bar_float(bar1.get(col, None)) == _canonical_bar_float(bar2.get(col, None))
        for col in FINGERPRINT_FIELDS
    )


def publication_check(
    first_reads: Mapping[str, pd.DataFrame | None],
    second_reads: Mapping[str, pd.DataFrame | None],
    session_date: date,
    *,
    venue: str | VenueSpec = "cn",
    first_http_attempts: int | None = None,
    second_http_attempts: int | None = None,
) -> PublicationCheckResult:
    """Verify the market-wide publication gate on two independent benchmark reads (design D5).

    Passes iff:
    1. Neither read was served purely from cache (when HTTP attempt counts are supplied,
       both ``first_http_attempts >= 1`` and ``second_http_attempts >= 1``).
    2. Every venue benchmark (``510300.SH`` and ``159919.SZ`` for ``cn``) cleans cleanly
       and ends on ``session_date`` in both reads (never truncated if ahead).
    3. Both reads' T bar have finite OHLC with ``close > 0`` and ``volume > 0``.
    4. T bar volume is ``>= FINALITY_VOLUME_RATIO`` (30%) of the median of the
       preceding 20 trading bars' volumes (requiring 20 finite positive prior volumes).
    5. Both reads' T bar OHLCV + ``amount`` are field-for-field identical.
    """
    spec = get_venue(venue)
    if (first_http_attempts is not None and first_http_attempts < 1) or (
        second_http_attempts is not None and second_http_attempts < 1
    ):
        return PublicationCheckResult(
            passed=False,
            reason="cache_hit_no_http",
            details={
                "first_http_attempts": first_http_attempts,
                "second_http_attempts": second_http_attempts,
            },
        )

    for code in spec.benchmarks:
        raw1 = first_reads.get(code)
        raw2 = second_reads.get(code)
        if raw1 is None or raw2 is None:
            return PublicationCheckResult(
                passed=False,
                reason="missing_benchmark",
                details={"benchmark": code},
            )
        c1 = clean_frame(raw1)
        c2 = clean_frame(raw2)
        if not c1.valid or c1.frame is None or not c2.valid or c2.frame is None:
            return PublicationCheckResult(
                passed=False,
                reason="invalid_frame",
                details={"benchmark": code, "first_reason": c1.reason, "second_reason": c2.reason},
            )
        d1 = c1.frame.index[-1].date()
        d2 = c2.frame.index[-1].date()
        if d1 != session_date or d2 != session_date:
            reason = "ahead_of_session_date" if (d1 > session_date or d2 > session_date) else "not_on_session_date"
            return PublicationCheckResult(
                passed=False,
                reason=reason,
                details={"benchmark": code, "first_date": d1, "second_date": d2},
            )

        bar1 = c1.frame.iloc[-1]
        bar2 = c2.frame.iloc[-1]
        for label, bar in (("first", bar1), ("second", bar2)):
            ohlc = [float(bar[k]) for k in ("open", "high", "low", "close")]
            vol = float(bar["volume"])
            if not all(np.isfinite(ohlc)) or ohlc[3] <= 0 or not np.isfinite(vol) or vol <= 0:
                return PublicationCheckResult(
                    passed=False,
                    reason="invalid_ohlc",
                    details={"benchmark": code, "read": label},
                )

        if bar_fingerprint(bar1) != bar_fingerprint(bar2) or not _bar_fields_equal(bar1, bar2):
            return PublicationCheckResult(
                passed=False,
                reason="fingerprint_changed",
                details={
                    "benchmark": code,
                    "first_fp": bar_fingerprint(bar1),
                    "second_fp": bar_fingerprint(bar2),
                },
            )

        # Require 20 preceding finite positive volume bars before T.
        for label, frame in (("first", c1.frame), ("second", c2.frame)):
            if len(frame) < 21:
                return PublicationCheckResult(
                    passed=False,
                    reason="insufficient_volume_history",
                    details={"benchmark": code, "read": label, "bars": len(frame)},
                )
            prev20 = frame.iloc[-21:-1]["volume"].to_numpy(dtype=float)
            if not (np.isfinite(prev20).all() and (prev20 > 0).all()):
                return PublicationCheckResult(
                    passed=False,
                    reason="insufficient_volume_history",
                    details={"benchmark": code, "read": label},
                )
            med20 = float(np.median(prev20))
            t_vol = float(frame.iloc[-1]["volume"])
            if t_vol < spec.finality_volume_ratio * med20:
                return PublicationCheckResult(
                    passed=False,
                    reason="low_volume",
                    details={
                        "benchmark": code,
                        "read": label,
                        "t_volume": t_vol,
                        "median_20d": med20,
                        "ratio": t_vol / med20 if med20 > 0 else 0.0,
                    },
                )

    return PublicationCheckResult(passed=True)


# ---------------------------------------------- pure indicator computation


@dataclass(frozen=True)
class MemberInput:
    """Single canonical ``(type, code)`` input to :func:`compute_rows`."""

    type: str
    code: str
    frame: pd.DataFrame | None
    source: str = "tickflow"
    read_at: datetime | None = None


@dataclass(frozen=True)
class ComputedIndicatorRow:
    """Pure computed snapshot row for one canonical ``(type, code)`` (design D2 / D7).

    Carries ONLY the five direct strength indicators plus row metadata. Never
    contains ``rsrs_beta``, ``rsrs_r2``, composite scores, or ranks.
    """

    session_date: date
    type: str
    code: str
    last_bar_date: date
    is_fresh: bool
    bar_fp: str | None
    read_at: datetime | None
    bars_count: int
    gapped: bool
    source: str
    calc_version: int
    close: float | None
    amount_20d_med: float | None
    slope20: float | None
    slope26: float | None
    eff25: float | None
    rsrs_z40: float | None
    rsrs_z120: float | None


def _clean_float(val: float) -> float | None:
    if not np.isfinite(val):
        return None
    return 0.0 if val == 0.0 else float(val)


def _score_log_slope_chunked(
    items: list[tuple[tuple[str, str], np.ndarray]],
    n: int,
    chunk_size: int,
) -> dict[tuple[str, str], float | None]:
    out: dict[tuple[str, str], float | None] = {}
    for start in range(0, len(items), chunk_size):
        chunk = items[start : start + chunk_size]
        panel = pd.DataFrame(
            np.column_stack([arr for _, arr in chunk]),
            index=pd.RangeIndex(n),
            columns=range(len(chunk)),
        )
        with np.errstate(all="ignore"):
            scores = log_slope_score(panel, n, annual=250, weights="quadratic")
        last = scores.iloc[-1].to_numpy(dtype=float)
        for idx, (key, _) in enumerate(chunk):
            out[key] = _clean_float(float(last[idx]))
    return out


def _score_efficiency_chunked(
    items: list[tuple[tuple[str, str], np.ndarray, np.ndarray, np.ndarray, np.ndarray]],
    n: int,
    chunk_size: int,
) -> dict[tuple[str, str], float | None]:
    out: dict[tuple[str, str], float | None] = {}
    k = n + 1
    for start in range(0, len(items), chunk_size):
        chunk = items[start : start + chunk_size]
        idx_range = pd.RangeIndex(k)
        cols = range(len(chunk))
        bars = Bars(
            open=pd.DataFrame(np.column_stack([it[1] for it in chunk]), index=idx_range, columns=cols),
            high=pd.DataFrame(np.column_stack([it[2] for it in chunk]), index=idx_range, columns=cols),
            low=pd.DataFrame(np.column_stack([it[3] for it in chunk]), index=idx_range, columns=cols),
            close=pd.DataFrame(np.column_stack([it[4] for it in chunk]), index=idx_range, columns=cols),
        )
        with np.errstate(all="ignore"):
            scores = efficiency_score(bars, n)
        last = scores.iloc[-1].to_numpy(dtype=float)
        for j, it in enumerate(chunk):
            out[it[0]] = _clean_float(float(last[j]))
    return out


def _score_rsrs_chunked(
    items: list[tuple[tuple[str, str], np.ndarray, np.ndarray]],
    n: int,
    z_window: int,
    chunk_size: int,
) -> dict[tuple[str, str], float | None]:
    out: dict[tuple[str, str], float | None] = {}
    k = n + z_window
    for start in range(0, len(items), chunk_size):
        chunk = items[start : start + chunk_size]
        idx_range = pd.RangeIndex(k)
        cols = range(len(chunk))
        high_df = pd.DataFrame(np.column_stack([it[1] for it in chunk]), index=idx_range, columns=cols)
        low_df = pd.DataFrame(np.column_stack([it[2] for it in chunk]), index=idx_range, columns=cols)
        with np.errstate(all="ignore"):
            scores = rsrs_momentum_score(
                Bars(high_df, high_df, low_df, high_df), n, z_window=z_window
            )
        last = scores.iloc[-1].to_numpy(dtype=float)
        for j, it in enumerate(chunk):
            out[it[0]] = _clean_float(float(last[j]))
    return out


def compute_rows(
    members: Sequence[MemberInput],
    session_date: date,
    *,
    chunk_size: int = PANEL_CHUNK_SIZE,
    amount_unit_multipliers: Mapping[tuple[str, str], float] | None = None,
    calc_version: int = CALC_VERSION,
) -> dict[tuple[str, str], ComputedIndicatorRow]:
    """Compute the five direct indicators for each non-missing ``(type, code)`` member.

    Panel-chunks eligible tails by ``chunk_size`` (512 by default) with zero
    cross-member date alignment so every column is bit-identical to scoring that
    member's own tail alone, independent of batch composition or chunk size.
    Missing frames (empty, invalid, or ``ahead`` of ``session_date``) are omitted.
    """
    if chunk_size < 1:
        raise ValueError(f"chunk_size must be >= 1, got {chunk_size}")
    unit_map = (
        VERIFIED_AMOUNT_UNIT_MULTIPLIERS
        if amount_unit_multipliers is None
        else amount_unit_multipliers
    )

    # First pass: clean & classify each canonical (type, code) member and gather
    # eligible per-indicator tail arrays.
    meta_by_key: dict[tuple[str, str], tuple[MemberInput, ClassificationResult, pd.DataFrame]] = {}
    slope20_in: list[tuple[tuple[str, str], np.ndarray]] = []
    slope26_in: list[tuple[tuple[str, str], np.ndarray]] = []
    eff25_in: list[tuple[tuple[str, str], np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = []
    rsrs40_in: list[tuple[tuple[str, str], np.ndarray, np.ndarray]] = []
    rsrs120_in: list[tuple[tuple[str, str], np.ndarray, np.ndarray]] = []

    seen_keys: set[tuple[str, str]] = set()
    for member in members:
        key = (member.type, member.code)
        if key in seen_keys:
            raise ValueError(f"duplicate canonical member key {key!r}")
        seen_keys.add(key)
        cls = classify(member.frame, session_date)
        if cls.status == "missing" or cls.cleaned is None or cls.cleaned.frame is None:
            continue
        frame = cls.cleaned.frame
        meta_by_key[key] = (member, cls, frame)
        n_rows = len(frame)

        close_arr = frame["close"].to_numpy(dtype=float)
        if n_rows >= 20:
            c20 = close_arr[-20:]
            if np.isfinite(c20).all() and (c20 > 0).all():
                slope20_in.append((key, c20))
        if n_rows >= 26:
            c26 = close_arr[-26:]
            if np.isfinite(c26).all() and (c26 > 0).all():
                slope26_in.append((key, c26))
                o26 = frame["open"].to_numpy(dtype=float)[-26:]
                h26 = frame["high"].to_numpy(dtype=float)[-26:]
                l26 = frame["low"].to_numpy(dtype=float)[-26:]
                if (
                    np.isfinite(o26).all()
                    and (o26 > 0).all()
                    and np.isfinite(h26).all()
                    and (h26 > 0).all()
                    and np.isfinite(l26).all()
                    and (l26 > 0).all()
                ):
                    eff25_in.append((key, o26, h26, l26, c26))

        if n_rows >= 60:
            high_arr = frame["high"].to_numpy(dtype=float)
            low_arr = frame["low"].to_numpy(dtype=float)
            h60, l60 = high_arr[-60:], low_arr[-60:]
            if (
                np.isfinite(h60).all()
                and np.isfinite(l60).all()
                and not has_flat_window(h60, 20, 40)
                and not has_flat_window(l60, 20, 40)
            ):
                rsrs40_in.append((key, h60, l60))
            if n_rows >= 140:
                h140, l140 = high_arr[-140:], low_arr[-140:]
                if (
                    np.isfinite(h140).all()
                    and np.isfinite(l140).all()
                    and not has_flat_window(h140, 20, 120)
                    and not has_flat_window(l140, 20, 120)
                ):
                    rsrs120_in.append((key, h140, l140))

    # Second pass: score eligible tails in 512-member chunks.
    slope20_map = _score_log_slope_chunked(slope20_in, 20, chunk_size)
    slope26_map = _score_log_slope_chunked(slope26_in, 26, chunk_size)
    eff25_map = _score_efficiency_chunked(eff25_in, 25, chunk_size)
    rsrs40_map = _score_rsrs_chunked(rsrs40_in, 20, 40, chunk_size)
    rsrs120_map = _score_rsrs_chunked(rsrs120_in, 20, 120, chunk_size)

    rows: dict[tuple[str, str], ComputedIndicatorRow] = {}
    for key, (member, cls, frame) in meta_by_key.items():
        is_fresh = cls.status == "fresh"
        last_close_raw = float(frame["close"].iloc[-1])
        close_val = (
            _clean_float(last_close_raw)
            if np.isfinite(last_close_raw) and last_close_raw > 0
            else None
        )

        amount_med: float | None = None
        mult = unit_map.get((member.source, member.type))
        if mult is not None and len(frame) >= 20:
            amt20 = frame["amount"].to_numpy(dtype=float)[-20:]
            if np.isfinite(amt20).all() and (amt20 > 0).all():
                amount_med = _clean_float(float(np.median(amt20 * mult)))

        assert cls.last_bar_date is not None and cls.cleaned is not None
        rows[key] = ComputedIndicatorRow(
            session_date=session_date,
            type=member.type,
            code=member.code,
            last_bar_date=cls.last_bar_date,
            is_fresh=is_fresh,
            bar_fp=bar_fingerprint(frame.iloc[-1]) if is_fresh else None,
            read_at=member.read_at if is_fresh else None,
            bars_count=cls.cleaned.bars_count,
            gapped=cls.cleaned.gapped,
            source=member.source,
            calc_version=calc_version,
            close=close_val,
            amount_20d_med=amount_med,
            slope20=slope20_map.get(key),
            slope26=slope26_map.get(key),
            eff25=eff25_map.get(key),
            rsrs_z40=rsrs40_map.get(key),
            rsrs_z120=rsrs120_map.get(key),
        )
    return rows


# --------------------------------------------------------- job fingerprint


def job_fingerprint(job: Any) -> str | None:
    """16-hex-char fingerprint bound to ``job.incarnation`` (design D10).

    Formula: ``sha256(incarnation | job_name | canonical params | code | frequency)[:16]``.
    Excludes ``id`` and ``created_at``. Returns ``None`` (fail closed) when
    ``incarnation`` is missing/empty. Matches ``runner.job_fingerprint`` verbatim.
    """
    if isinstance(job, Mapping):
        inc = job.get("incarnation")
        job_name = job.get("job_name")
        params = job.get("params")
        code = job.get("code")
        frequency = job.get("frequency")
    else:
        inc = getattr(job, "incarnation", None)
        job_name = getattr(job, "job_name", None)
        params = getattr(job, "params", None)
        code = getattr(job, "code", None)
        frequency = getattr(job, "frequency", None)

    if not inc:
        return None
    canonical_params = json.dumps(
        params or {},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    raw = f"{inc}|{job_name}|{canonical_params}|{code or ''}|{frequency}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
