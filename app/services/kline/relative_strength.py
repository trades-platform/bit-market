"""On-demand Weinstein RS series for the K-line chart payload.

Called from the (synchronous, threadpool-run) chart payload endpoints, this
service resolves which benchmarks a stock's RS runs against, deep-fetches the
stock's and benchmarks' bars at the chart's interval, computes the RS series,
and splices it onto the payload's own dates as ``rs_{benchmark_code}``
indicator series under the ``rs`` sub-panel.

Two implementation notes that shape the shape of this module:

* **Sync leaf access to the mapping tables.** The payload endpoints are
  ``def`` (threadpool) while the app's ORM is async; sharing the async
  engine across ad-hoc loops is unsafe. The catalogue/mapping reads and the
  lazy materialization are therefore done over a short-lived ``sqlite3``
  connection (WAL-compatible, one per call). The admin PUT/GET endpoints use
  the normal async ORM — SQLite itself is the consistency arbiter.
* **Deep fetch.** The chart's visible range is typically *shorter* than the
  RS window (a one-year daily view vs the 260-bar annual norm; a five-day 1m
  view vs the 1200-bar weekly norm), so the computation fetches with a start
  deep enough to fill the SMA window behind the view (window + visible-span
  + calendar slack), then splices onto the payload's dates. A shallower
  history simply leaves warmup nulls at the left edge, never wrong values.
"""

from __future__ import annotations

import math
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import pandas as pd
import structlog
from core_data import get_kline

from app.core.markets import SECTOR_DOMAINS
from app.services.analysis.relative_strength import rs_series

if TYPE_CHECKING:
    from app.services.kline.models import ChartPayload, RsConfig

logger = structlog.get_logger(__name__)

_DAILY = "1d"
#: Bars of each intraday interval per A-share trading day (four-hour
#: session). Calibrated against tickflow's actual bucketing (000300,
#: 2026-09-04): the 2h interval buckets by session half — one bar ending
#: 11:30, one ending 15:00 — not by clock hours.
_BARS_PER_DAY = {"1m": 240, "5m": 48, "15m": 16, "30m": 8, "60m": 4, "2h": 2}
#: The intraday norm ladder, in trading days: the norm matches the timescale
#: of the decisions made on that interval — a weekly-timescale norm on 1m up
#: to a half-year norm on 2h. Deliberately NOT the daily family's annual
#: norm: a year of minute bars is unfetchable, and a five-day view under an
#: annual norm is a line with no in-view structure. The families are
#: semantically distinct and their values are not comparable across
#: intervals.
_INTRADAY_NORM_DAYS = {"1m": 5, "5m": 10, "15m": 21, "30m": 42, "60m": 63, "2h": 126}
#: Intervals RS is offered on: the daily family keeps the book's annual
#: norm, intraday runs the ladder above.
_SUPPORTED_INTERVALS = frozenset({_DAILY, "1w", "1M", *_INTRADAY_NORM_DAYS})
#: Default SMA window per interval, in bars of that interval: the book's
#: 52-week norm for the daily family, the ladder converted to bars for
#: intraday.
_DEFAULT_WINDOW = {_DAILY: 260, "1w": 52, "1M": 12} | {
    iv: days * _BARS_PER_DAY[iv] for iv, days in _INTRADAY_NORM_DAYS.items()
}
#: Deep-fetch sizing per interval: how many calendar days a bar spans
#: (weekends/holidays slack, the screening pipeline's convention). The fetch
#: start is anchored to the payload's earliest visible date minus one window,
#: so RS covers whatever range the chart asks for — not a fixed lookback.
#: Intraday bars are sub-day: one trading day spans ~1.5 calendar days
#: (365/243), so a ladder window of N trading days anchors N × 1.5 days
#: behind the view.
_DAYS_PER_BAR = {_DAILY: 2.0, "1w": 8.0, "1M": 35.0} | {
    iv: 1.5 / _BARS_PER_DAY[iv] for iv in _BARS_PER_DAY
}
_CN_STOCK_TYPE = "cn_stock"
_ETF_TYPE = "etf"
_SECTOR_TYPE = "sector"
#: CN-listed fund code prefixes (exchange-allocated ranges): SH 50 (LOF),
#: 51/56/58 (ETF/科创ETF), SZ 15 (ETF), 16 (LOF). A-share equity prefixes
#: (SH 600/601/603/605/688/689, SZ 000/001/002/003/300/301) do not overlap,
#: so the prefix alone identifies the family — the app's ETF charts mostly
#: arrive through the equity auto-route (the request layer drops an empty
#: market) and materialize cn_stock-typed rows; the fund default must reach
#: those rows too, not just etf-typed ones.
_FUND_CODE_PREFIXES = ("50", "51", "56", "58", "15", "16")
#: The size-neutral materialization default for the board and fund
#: families: 中证全指 (000985), a whole-market baseline. 沪深300 is
#: large-cap biased — a mid/small-cap board's (or fund's) RS against it
#: conflates size rotation with the instrument's own strength. Equity rows
#: keep the first-by-sort default (沪深300).
_ALL_SHARE_DEFAULT_BENCHMARK = "000985"
#: The payload ``market`` values RS serves: A-share equities and CN ETFs
# (``None`` is core-data's auto-route for a 6-digit CN code — which covers
# both, so the explicit domains and the auto route agree; an ETF vs its
# parent index is premium/discount, a meaningful RS).
_CN_MARKETS = frozenset({None, "cn_stock", "cn_etf"})
_CN_EQUITY_CODE = re.compile(r"^\d{6}$")


#: Short-TTL in-process frame memo. Benchmark bars are independent of the
#: charted symbol, so every chart open would otherwise re-request the same
#: 沪深300 frame; a 10-minute-old frame is indistinguishable on a
#: norm-relative indicator (annual norm on the daily family, days-scale on
#: intraday). Lock-protected (chart endpoints run in the
#: threadpool) and bounded (oldest entry evicted).
_FRAME_TTL_SECONDS = 600
_FRAME_CACHE_MAX = 64
_frame_cache: "OrderedDict[tuple, tuple[float, pd.DataFrame]]" = OrderedDict()
_frame_lock = threading.Lock()


def _cached_frame(
    key: tuple, loader: Callable[[], "pd.DataFrame | None"]
) -> "pd.DataFrame | None":
    """Return the memoized frame for *key*, fetching via *loader* on miss."""
    now = time.monotonic()
    with _frame_lock:
        hit = _frame_cache.get(key)
        if hit is not None and now - hit[0] < _FRAME_TTL_SECONDS:
            _frame_cache.move_to_end(key)
            return hit[1]
    df = loader()
    if df is not None and not df.empty:
        with _frame_lock:
            _frame_cache[key] = (now, df)
            _frame_cache.move_to_end(key)
            while len(_frame_cache) > _FRAME_CACHE_MAX:
                _frame_cache.popitem(last=False)
    return df


def effective_window(interval: str, window: int) -> int:
    """The SMA window in *interval* bars: an explicit value, or the
    interval's default — annual-equivalent on the daily family, the
    trading-day ladder converted to bars on intraday."""
    return int(window) if window and int(window) > 0 else _DEFAULT_WINDOW[interval]


def is_rs_eligible(symbol: str, market: str | None) -> bool:
    """Whether *symbol* under *market* is in RS's domain: a CN-listed
    instrument (6-digit code under the equity markets or core-data's auto
    route) or a sector board — any of the 板块 domains, addressed by board
    NAME or numeric board code alike."""
    if market in _CN_MARKETS:
        return bool(_CN_EQUITY_CODE.match(symbol))
    return market in SECTOR_DOMAINS


def _type_for(market: str | None) -> str:
    """The mapping-table instrument type for a chart request's market hint.

    ``None`` (core-data's auto route) maps to ``cn_stock``: an ETF charted
    without a market hint therefore materializes stock-typed mapping rows,
    while the same ETF sent as ``cn_etf`` gets ``etf`` rows — two independent
    mapping sets with independent defaults. Harmless (each request resolves
    its own consistently) but worth knowing when inspecting the table. The
    板块 domains map to ``sector`` rows keyed by the requested identifier
    (board name or numeric code) — the same split, one more time.
    """
    if market in SECTOR_DOMAINS:
        return _SECTOR_TYPE
    return _ETF_TYPE if market == "cn_etf" else _CN_STOCK_TYPE


def _db_path() -> str:
    from app.core.config import get_settings

    url = get_settings().database_url
    prefix = "sqlite+aiosqlite:///"
    if url.startswith(prefix):
        return url[len(prefix) :]
    raise RuntimeError(f"relative-strength chart path requires sqlite, got {url!r}")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path(), timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _enabled_benchmarks(conn: sqlite3.Connection) -> list[str]:
    """Enabled benchmark codes in catalogue sort order."""
    rows = conn.execute(
        "SELECT code FROM rs_benchmarks WHERE enabled = 1 ORDER BY sort_order"
    ).fetchall()
    return [str(code) for (code,) in rows]


def _mapping(conn: sqlite3.Connection, type_: str, code: str) -> list[tuple[str, int]]:
    """The instrument's mapping rows as ``(benchmark_code, is_default)``."""
    rows = conn.execute(
        "SELECT benchmark_code, is_default FROM relative_strength_map"
        " WHERE type = ? AND code = ?",
        (type_, code),
    ).fetchall()
    return [(str(bench), int(flag)) for bench, flag in rows]


def _is_fund_code(code: str) -> bool:
    """Whether *code* is a CN-listed fund (ETF/LOF) by its exchange prefix."""
    return code.startswith(_FUND_CODE_PREFIXES)


def _uses_all_share_default(type_: str, code: str) -> bool:
    """Whether the family's materialization default is 中证全指: sector
    boards, etf-typed rows, and fund-prefixed codes (which covers the
    equity auto-route path — those materialize cn_stock-typed rows)."""
    return type_ in (_SECTOR_TYPE, _ETF_TYPE) or _is_fund_code(code)


def _materialize_default_mapping(
    conn: sqlite3.Connection, type_: str, code: str, enabled: list[str]
) -> None:
    """Create the instrument's default mapping: one row per enabled
    benchmark, the family's default flagged. ``INSERT OR IGNORE`` on the
    pair-unique key makes concurrent workers converge instead of
    duplicating; the partial default-unique index makes the flagged inserts
    converge the same way. Never touches an instrument that already has
    rows. The flagged default is 中证全指 for the board and fund families
    (size-neutral whole-market baseline — see
    ``_ALL_SHARE_DEFAULT_BENCHMARK``) and the first-by-sort entry (沪深300)
    for equities.
    """
    default_pos = (
        enabled.index(_ALL_SHARE_DEFAULT_BENCHMARK)
        if _uses_all_share_default(type_, code) and _ALL_SHARE_DEFAULT_BENCHMARK in enabled
        else 0
    )
    conn.executemany(
        "INSERT OR IGNORE INTO relative_strength_map"
        " (type, code, benchmark_code, is_default, created_at)"
        " VALUES (?, ?, ?, ?, datetime('now'))",
        [
            (type_, code, bench, 1 if i == default_pos else 0)
            for i, bench in enumerate(enabled)
        ],
    )
    conn.commit()


def resolve_benchmarks(
    code: str, explicit: list[str], market: str | None = None
) -> list[str]:
    """Benchmarks to compute for *code*: the explicit list as-is, else default
    resolution (the instrument's default benchmark; disabled → first enabled
    mapped by sort order; unmapped → materialize, then the same rule).
    """
    type_ = _type_for(market)
    # closing(): sqlite3's own context manager scopes a transaction but never
    # closes the connection, which would leak one per chart request.
    with closing(_connect()) as conn:
        if explicit:
            return list(explicit)
        enabled = _enabled_benchmarks(conn)
        if not enabled:
            return []
        rows = _mapping(conn, type_, code)
        if not rows:
            _materialize_default_mapping(conn, type_, code, enabled)
            rows = _mapping(conn, type_, code)
        enabled_set = set(enabled)
        for bench, flag in rows:
            if flag and bench in enabled_set:
                return [bench]
        # The flagged default is missing/disabled: first enabled mapped row
        # in catalogue order.
        mapped = {bench for bench, _flag in rows}
        for bench in enabled:
            if bench in mapped:
                return [bench]
        return []


def _fetch_start(interval: str, window: int, payload_dates: list[str]) -> datetime:
    """One window of bars behind the payload's earliest visible date.

    Anchored to the view, not to "now": a chart asking for ten years of
    monthly bars gets RS across all of them, while a one-year view still
    fetches only window + view. The per-bar day multipliers already carry
    weekend/holiday slack, so one window of days is a fetch-depth floor, not
    a tight bound.
    """
    earliest = pd.to_datetime(payload_dates).min()
    # Ceil, not int(): the window of days is a fetch-depth floor, and the
    # intraday multipliers make the product fractional (a 1m window is 7.5
    # calendar days) — truncating would shave up to a day off the floor. The
    # daily family's products are already integral, so this changes only
    # intraday anchoring.
    anchor = earliest - timedelta(days=math.ceil(window * _DAYS_PER_BAR[interval]))
    # Floor to midnight: the frame memo keys benchmark fetches by the
    # anchor's calendar date, and intraday views anchor at bar timestamps
    # (09:35, 14:50…) — without flooring, two same-day requests with
    # different anchors can share a cache entry whose frame starts most of a
    # session late for one of them. Midnight anchors make the date key exact
    # and the fetch a little deeper, never shallower.
    return anchor.normalize()


def compute_rs_series(
    symbol: str,
    interval: str,
    market: str | None,
    benchmarks: list[str],
    window: int,
    payload_dates: list[str],
) -> dict[str, list[float | None]]:
    """RS series per benchmark, spliced onto *payload_dates*.

    The pair's bars are fetched at *interval* (the daily family or an
    intraday ladder interval) so the window's norm matches the chart's
    timeframe. Each benchmark is fetched independently and fails soft: an
    unreachable index is skipped with a warning, never failing the chart.
    The stock frame is fetched once; if it cannot be fetched there is
    nothing to compute.
    """
    start = _fetch_start(interval, window, payload_dates)
    dates_idx = pd.to_datetime(payload_dates)

    stock_df: pd.DataFrame | None = None
    out: dict[str, list[float | None]] = {}
    for bench in benchmarks:
        try:
            bench_df = _cached_frame(
                ("bench", bench, interval, start.date()),
                lambda b=bench: get_kline(b, interval, market="cn_index", start=start),
            )
        except Exception as exc:  # noqa: BLE001 - one bad index never sinks the chart
            logger.warning("rs_chart.benchmark_failed", benchmark=bench, error=str(exc))
            continue
        if bench_df is None or bench_df.empty:
            logger.warning("rs_chart.benchmark_no_data", benchmark=bench)
            continue
        if stock_df is None:
            try:
                stock_df = _cached_frame(
                    ("stock", symbol, interval, market, start.date()),
                    lambda: get_kline(symbol, interval, market=market, start=start),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("rs_chart.stock_failed", symbol=symbol, error=str(exc))
                return {}
            if stock_df is None or stock_df.empty:
                logger.warning("rs_chart.stock_no_data", symbol=symbol)
                return {}
        frame = rs_series(stock_df, bench_df, int(window))
        if frame is None or frame.empty:
            continue
        aligned = frame["rs"].reindex(dates_idx)
        values = [None if pd.isna(v) else round(float(v), 4) for v in aligned]
        # A series that never fills within the view (window longer than the
        # pair's whole history — e.g. a legacy config asking for 260 monthly
        # bars) carries no information and would only render an empty pane.
        if all(v is None for v in values):
            logger.warning(
                "rs_chart.window_unfilled",
                benchmark=bench,
                window=window,
                interval=interval,
            )
            continue
        out[f"rs_{bench}"] = values
    return out


def _benchmark_names(codes: list[str]) -> dict[str, str]:
    """Catalogue display names for *codes* (any enabled state); missing → code."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT code, name FROM rs_benchmarks WHERE code IN "
            f"({','.join('?' * len(codes))})",
            codes,
        ).fetchall()
    return {str(code): str(name or code) for code, name in rows}


def attach_rs(
    payload: "ChartPayload",
    symbol: str,
    interval: str,
    market: str | None,
    rs: "RsConfig",
) -> None:
    """Attach RS series to *payload* in place; a no-op when out of domain.

    Gates: RS is offered for RS-domain instruments — A-share equities, CN
    ETFs, and sector boards (any 板块 domain, name or numeric code) — on
    the daily family (annual norm) and the six intraday intervals (the
    interval-matched norm ladder — a distinct semantic family whose values
    are not comparable with the daily family's). Any unexpected failure
    inside degrades to "no RS series" with a warning — the chart itself
    must never fail because of RS.
    """
    if not rs.enabled or interval not in _SUPPORTED_INTERVALS or not is_rs_eligible(symbol, market):
        return
    window = effective_window(interval, rs.window)
    try:
        benchmarks = resolve_benchmarks(symbol, rs.benchmarks, market)
        series = (
            compute_rs_series(symbol, interval, market, benchmarks, window, payload.dates)
            if benchmarks
            else {}
        )
        names = _benchmark_names(benchmarks) if series else {}
    except Exception as exc:  # noqa: BLE001 - degrade to a pane-less chart
        logger.warning("rs_chart.attach_failed", symbol=symbol, error=str(exc))
        return
    if not series:
        return
    payload.indicators.update(series)
    payload.indicator_map["rs"] = list(series)
    payload.sub_panels.append("rs")
    payload.rs_benchmark_names = {
        f"rs_{code}": names.get(code, code) for code in benchmarks if f"rs_{code}" in series
    }
