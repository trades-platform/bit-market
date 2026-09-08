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
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as _FutureTimeout
from contextlib import closing
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import pandas as pd
import structlog
from core_data import get_kline

from app.core.fetch_gates import nanhua_fetch_gate
from app.core.markets import FUTURES_DOMAINS, SECTOR_DOMAINS
from app.services.analysis.relative_strength import align_dates, compute_rs, rs_series

if TYPE_CHECKING:
    from app.services.kline.models import ChartPayload, RsConfig

logger = structlog.get_logger(__name__)

_DAILY = "1d"
#: Bars of each intraday interval per A-share trading day (four-hour
#: session). Calibrated against tickflow's actual bucketing (000300,
#: 2026-09-04): the 2h interval buckets by session half — one bar ending
#: 11:30, one ending 15:00 — not by clock hours.
_BARS_PER_DAY = {"1m": 240, "5m": 48, "15m": 16, "30m": 8, "60m": 4, "2h": 2}
#: The EQUITY intraday norm ladder, in trading days — tightened to about
#: one third of the original ladder (5/10/21/42/63/126; the two densest
#: rungs round to 2 and 3): the old norms' warmup fetch reached months
#: behind the view (half a year on 2h, the whole view again on 1m),
#: disproportionate for intraday horizons. The tightened norms keep every
#: window 84–480 bars and at most ~40% of the view (1m; less on coarser
#: intervals). Still deliberately NOT the daily family's annual norm — a
#: year of minute bars is unfetchable, and a view under an annual norm is
#: a line with no in-view structure. Norm families are semantically
#: distinct and their values are not comparable across intervals.
_EQUITY_NORM_DAYS = {"1m": 2, "5m": 3, "15m": 7, "30m": 14, "60m": 21, "2h": 42}
#: The FUTURES intraday norm ladder — variety-calibrated (see
#: ``_calibrated_window``) and unchanged from the rs-futures-intraday
#: semantics; futures 1m stays excluded (the nanhua gateway serves at
#: most one page).
_FUTURES_NORM_DAYS = {"5m": 10, "15m": 21, "30m": 42, "60m": 63, "2h": 126}
#: Intraday interval membership across both families.
_INTRADAY_NORM_DAYS = {**_FUTURES_NORM_DAYS, **_EQUITY_NORM_DAYS}
#: Intervals RS is offered on: the daily family keeps the book's annual
#: norm, intraday runs the ladder above.
_SUPPORTED_INTERVALS = frozenset({_DAILY, "1w", "1M", *_INTRADAY_NORM_DAYS})
#: The daily family (annual-equivalent norm): the annual norm applies to
#: these intervals for every RS-eligible family.
_DAILY_FAMILY = frozenset({_DAILY, "1w", "1M"})
#: The intraday ladder minus 1m — the intervals futures RS is offered on.
#: 1m is excluded because the nanhua gateway serves at most one page (~799
#: bars) per fetch regardless of `start`, and the 1m norm (5 trading days,
#: ≥1200 bars for every variety) is unreachable within a page.
_FUTURES_INTRADAY = frozenset(_FUTURES_NORM_DAYS)
#: Futures RS intervals: the daily family plus the ladder minus 1m.
_FUTURES_RS_INTERVALS = _DAILY_FAMILY | _FUTURES_INTRADAY
#: Default SMA window per interval, in bars of that interval: the book's
#: 52-week norm for the daily family, the ladder converted to bars for
#: intraday.
_DEFAULT_WINDOW = {_DAILY: 260, "1w": 52, "1M": 12} | {
    iv: days * _BARS_PER_DAY[iv] for iv, days in _EQUITY_NORM_DAYS.items()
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
_HK_STOCK_TYPE = "hk_stock"
_US_STOCK_TYPE = "us_stock"
#: The HK/US benchmark families' data markets — the domains the free chain
#: actually serves those markets' index bars under. Benchmark frames under
#: these markets fetch with a pinned tencent source: the domains' default
#: chain leads with tdx, which returns an empty frame (without error) for
#: index codes and so truncates the chain before tencent ever runs.
_TENCENT_PINNED_MARKETS = frozenset({_HK_STOCK_TYPE, _US_STOCK_TYPE})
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
_FUTURES_TYPE = "futures"
#: The commodity family's materialization default: 南华商品指数 (NHCI) —
#: the commodity complex's size-neutral whole-basket baseline, the same
#: reasoning as the all-share default (variety vs complex = rotation, not
#: size). Variety→family index auto-matching is deliberately absent; users
#: can save a family index per variety.
_COMMODITY_DEFAULT_BENCHMARK = "NHCI"
#: Stock-index futures varieties -> their parent (underlying) index; the
#: same premium/discount semantics as an ETF vs its parent.
_STOCK_INDEX_PARENTS = {
    "IF": "000300",
    "IH": "000016",
    "IC": "000905",
    "IM": "000852",
}
#: Treasury-bond futures varieties: no applicable benchmark on the free
#: chain (no bond index), so they neither materialize nor carry RS.
_BOND_VARIETIES = frozenset({"T", "TF", "TS", "TL"})
#: The alphabetic variety segment of a futures code (``rb2610`` / ``RB8888``
#: / ``IF9999`` → the leading letters; nanhua main codes are lowercase,
#: index codes uppercase). Classification matches this segment exactly —
#: a prefix match would misfile TA (PTA) under the bond variety T.
_VARIETY_SEGMENT = re.compile(r"^[A-Za-z]+")
#: The payload ``market`` values RS serves: A-share equities and CN ETFs
# (``None`` is core-data's auto-route for a 6-digit CN code — which covers
# both, so the explicit domains and the auto route agree; an ETF vs its
# parent index is premium/discount, a meaningful RS).
_CN_MARKETS = frozenset({None, "cn_stock", "cn_etf"})
_CN_EQUITY_CODE = re.compile(r"^\d{6}$")
#: HK codes are 5-digit exchange numbers (00700); US codes are letter-led
#: tickers (AAPL). Both daily-family only — no free source serves HK/US
#: index intraday bars, so there is no benchmark to run against.
_HK_EQUITY_CODE = re.compile(r"^\d{5}$")
_US_EQUITY_CODE = re.compile(r"^[A-Za-z]")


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

#: Per-request time budget for RS frame fetches (rs-latency design D2): a
#: fetch that cannot finish inside the budget is treated as unfetchable —
#: omitted with a warning, request completing — instead of riding out an
#: upstream fallback chain. The abandoned fetch keeps running in its worker
#: thread; its result is discarded (next request retries).
_FETCH_BUDGET_SECONDS = 2.0
_FETCH_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="rs-fetch")


class _BudgetExceededError(Exception):
    """An RS frame fetch blew the per-request time budget."""


class _Inflight:
    """Single-flight slot: one loader runs, waiters share its result."""

    __slots__ = ("error", "event", "result")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: pd.DataFrame | None = None
        self.error: Exception | None = None


_frame_inflight: dict[tuple, _Inflight] = {}


def _cached_frame(
    key: tuple, loader: Callable[[], "pd.DataFrame | None"]
) -> "pd.DataFrame | None":
    """Return the memoized frame for *key*, fetching via *loader* on miss.

    Single-flight: concurrent misses of one key share a single loader run
    (per-key in-flight slot) — a modal's parallel opens of sibling
    intervals must not stampede the same upstream frame.
    """
    now = time.monotonic()
    with _frame_lock:
        hit = _frame_cache.get(key)
        if hit is not None and now - hit[0] < _FRAME_TTL_SECONDS:
            _frame_cache.move_to_end(key)
            return hit[1]
        inflight = _frame_inflight.get(key)
        owner = inflight is None
        if owner:
            inflight = _Inflight()
            _frame_inflight[key] = inflight
    if not owner:
        inflight.event.wait()
        if inflight.error is not None:
            raise inflight.error
        return inflight.result
    try:
        df = loader()
        if df is not None and not df.empty:
            with _frame_lock:
                _frame_cache[key] = (time.monotonic(), df)
                _frame_cache.move_to_end(key)
                while len(_frame_cache) > _FRAME_CACHE_MAX:
                    _frame_cache.popitem(last=False)
        inflight.result = df
    except Exception as exc:
        inflight.error = exc
        raise
    finally:
        # Always release the slot's waiters — idempotent, and an owner
        # killed by a BaseException (no result, no error) must never leave
        # them waiting forever; they read result=None and degrade to
        # no-data.
        inflight.event.set()
        with _frame_lock:
            _frame_inflight.pop(key, None)
    return df


def effective_window(interval: str, window: int) -> int:
    """The SMA window in *interval* bars: an explicit value, or the
    interval's default — annual-equivalent on the daily family, the
    trading-day ladder converted to bars on intraday."""
    return int(window) if window and int(window) > 0 else _DEFAULT_WINDOW[interval]


def is_rs_eligible(symbol: str, market: str | None, interval: str | None = None) -> bool:
    """Whether *symbol* under *market* is in RS's domain: a CN-listed
    instrument (6-digit code under the equity markets or core-data's auto
    route), a sector board — any of the 板块 domains, addressed by board
    NAME or numeric board code alike — a futures contract under any of
    the four futures domains (daily family and the intraday ladder minus
    1m), or a Hong Kong / US equity, on the daily family only (pass
    *interval* to apply the interval restrictions). Bond-futures varieties
    carry no applicable benchmark and are never eligible."""
    if market in FUTURES_DOMAINS:
        if interval is not None and interval not in _FUTURES_RS_INTERVALS:
            return False
        return _futures_variety_family(symbol) != "bond"
    if market in _TENCENT_PINNED_MARKETS:
        shape = _HK_EQUITY_CODE if market == _HK_STOCK_TYPE else _US_EQUITY_CODE
        return bool(shape.match(symbol)) and (
            interval is None or interval in _DAILY_FAMILY
        )
    if market in _CN_MARKETS:
        return bool(_CN_EQUITY_CODE.match(symbol))
    return market in SECTOR_DOMAINS


def _futures_variety(code: str) -> str:
    """The code's alphabetic variety segment, uppercased (``rb2610`` → RB)."""
    match = _VARIETY_SEGMENT.match(code)
    return match.group(0).upper() if match else ""


def _futures_variety_family(code: str) -> str:
    """``"stock_index"`` / ``"bond"`` / ``"commodity"`` by exact variety
    match — everything unlisted is a commodity variety."""
    variety = _futures_variety(code)
    if variety in _STOCK_INDEX_PARENTS:
        return "stock_index"
    if variety in _BOND_VARIETIES:
        return "bond"
    return "commodity"


def _type_for(market: str | None) -> str:
    """The mapping-table instrument type for a chart request's market hint.

    ``None`` (core-data's auto route) maps to ``cn_stock``: an ETF charted
    without a market hint therefore materializes stock-typed mapping rows,
    while the same ETF sent as ``cn_etf`` gets ``etf`` rows — two independent
    mapping sets with independent defaults. Harmless (each request resolves
    its own consistently) but worth knowing when inspecting the table. The
    板块 domains map to ``sector`` rows keyed by the requested identifier
    (board name or numeric code), the futures domains map to ``futures``
    rows keyed by the charted code (contract, continuous series or variety
    index), and HK/US equities map to their own ``hk_stock``/``us_stock``
    types — the same split, one more time.
    """
    if market in SECTOR_DOMAINS:
        return _SECTOR_TYPE
    if market in FUTURES_DOMAINS:
        return _FUTURES_TYPE
    if market == _HK_STOCK_TYPE:
        return _HK_STOCK_TYPE
    if market == _US_STOCK_TYPE:
        return _US_STOCK_TYPE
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


def _enabled_benchmarks(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Enabled benchmark entries as ``(code, data market)`` in catalogue sort
    order — the market scopes each family's fallback default."""
    rows = conn.execute(
        "SELECT code, market FROM rs_benchmarks WHERE enabled = 1 ORDER BY sort_order"
    ).fetchall()
    return [(str(code), str(market)) for code, market in rows]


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


def _materialization_default(
    type_: str, code: str, enabled: list[tuple[str, str]]
) -> str | None:
    """The benchmark code to flag when first materializing, or ``None`` to
    materialize nothing (bond futures — no applicable benchmark, so no rows
    and no default). Equity rows take the first-by-sort entry (沪深300);
    sector boards and CN-listed funds take 中证全指; futures rows take the
    variety family's default — NHCI for commodities, the parent index for
    stock-index varieties; HK/US rows take the first-by-sort entry of their
    own market family (恒生指数 / 标普500). When the family default is absent
    or disabled, the first enabled entry of the same market family applies
    (a disabled NHCI falls to NHII, a disabled 恒指 to 恒生科技 — not across
    families).
    """
    codes = [bench for bench, _market in enabled]
    if type_ == _FUTURES_TYPE:
        family = _futures_variety_family(code)
        if family == "bond":
            return None
        preferred = (
            _COMMODITY_DEFAULT_BENCHMARK
            if family == "commodity"
            else _STOCK_INDEX_PARENTS[_futures_variety(code)]
        )
        if preferred in codes:
            return preferred
        market = "cn_future_index" if family == "commodity" else "cn_index"
        in_family = [bench for bench, m in enabled if m == market]
        return in_family[0] if in_family else codes[0]
    if type_ in _TENCENT_PINNED_MARKETS:
        # The type IS the market family for HK/US rows: first-by-sort within
        # it is the default (恒生指数 170 / 标普500 190 lead their families).
        in_family = [bench for bench, m in enabled if m == type_]
        return in_family[0] if in_family else codes[0]
    if _uses_all_share_default(type_, code) and _ALL_SHARE_DEFAULT_BENCHMARK in codes:
        return _ALL_SHARE_DEFAULT_BENCHMARK
    return codes[0]


def _materialize_default_mapping(
    conn: sqlite3.Connection, type_: str, code: str, enabled: list[tuple[str, str]]
) -> None:
    """Create the instrument's default mapping: one row per enabled
    benchmark, the family's default flagged. ``INSERT OR IGNORE`` on the
    pair-unique key makes concurrent workers converge instead of
    duplicating; the partial default-unique index makes the flagged inserts
    converge the same way. Never touches an instrument that already has
    rows (and writes nothing at all when the family has no default — bond
    futures).
    """
    default = _materialization_default(type_, code, enabled)
    if default is None:
        return
    conn.executemany(
        "INSERT OR IGNORE INTO relative_strength_map"
        " (type, code, benchmark_code, is_default, created_at)"
        " VALUES (?, ?, ?, ?, datetime('now'))",
        [
            (type_, code, bench, 1 if bench == default else 0)
            for bench, _market in enabled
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
            # A no-op for bond futures (no applicable default → no rows), so
            # they fall straight through to the empty resolution below.
            _materialize_default_mapping(conn, type_, code, enabled)
            rows = _mapping(conn, type_, code)
        enabled_set = {bench for bench, _market in enabled}
        for bench, flag in rows:
            if flag and bench in enabled_set:
                return [bench]
        # The flagged default is missing/disabled: first enabled mapped row
        # in catalogue order.
        mapped = {bench for bench, _flag in rows}
        for bench, _market in enabled:
            if bench in mapped:
                return [bench]
        return []


def _fetch_start(
    interval: str, window: int, payload_dates: list[str], market: str | None = None
) -> datetime:
    """One window of bars behind the payload's earliest visible date.

    Anchored to the view, not to "now": a chart asking for ten years of
    monthly bars gets RS across all of them, while a one-year view still
    fetches only window + view. The per-bar day multipliers already carry
    weekend/holiday slack, so one window of days is a fetch-depth floor, not
    a tight bound.

    Futures intraday anchors by calendar days from the ladder (design D4):
    the window there is calibrated from the joined data *after* the fetch,
    so the anchor cannot depend on it — and a trading day spans ~1.5
    calendar days whatever the session length.
    """
    earliest = pd.to_datetime(payload_dates).min()
    # Ceil, not int(): the window of days is a fetch-depth floor, and the
    # intraday multipliers make the product fractional (a 1m window is 7.5
    # calendar days) — truncating would shave up to a day off the floor. The
    # daily family's products are already integral, so this changes only
    # intraday anchoring.
    if market in FUTURES_DOMAINS and interval in _FUTURES_INTRADAY:
        days = math.ceil(_FUTURES_NORM_DAYS[interval] * 1.5) + 2
        return (earliest - timedelta(days=days)).normalize()
    anchor = earliest - timedelta(days=math.ceil(window * _DAYS_PER_BAR[interval]))
    # Floor to midnight: the frame memo keys benchmark fetches by the
    # anchor's calendar date, and intraday views anchor at bar timestamps
    # (09:35, 14:50…) — without flooring, two same-day requests with
    # different anchors can share a cache entry whose frame starts most of a
    # session late for one of them. Midnight anchors make the date key exact
    # and the fetch a little deeper, never shallower.
    return anchor.normalize()


def rs_will_attach(symbol: str, market: str | None, interval: str, rs: RsConfig) -> bool:
    """Whether ``attach_rs`` will attempt series for this request."""
    return bool(
        rs.enabled
        and interval in _SUPPORTED_INTERVALS
        and is_rs_eligible(symbol, market, interval)
    )


def warmup_fetch_start(
    interval: str, market: str | None, view_start: datetime, window: int = 0
) -> datetime:
    """The fetch start deep enough to cover the RS warmup behind *view_start*.

    Mirrors the anchor ``compute_rs_series`` derives from the payload's
    dates, so the caller can fetch one deep frame (view + warmup) and hand
    it to ``attach_rs`` — the visible window is never fetched twice
    (rs-latency design D3).
    """
    if not (market in FUTURES_DOMAINS and interval in _FUTURES_INTRADAY):
        window = effective_window(interval, window)
    return _fetch_start(interval, window, [view_start], market)


def _benchmark_markets(codes: list[str]) -> dict[str, str]:
    """Catalogue data markets for *codes*; a code absent from the catalogue
    (explicit requests are not validated against it) defaults to the equity
    index route."""
    if not codes:
        return {}
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT code, market FROM rs_benchmarks WHERE code IN "
            f"({','.join('?' * len(codes))})",
            codes,
        ).fetchall()
    markets = {str(code): str(market) for code, market in rows}
    return {code: markets.get(code, "cn_index") for code in codes}


def _fetch_frame(
    code: str, interval: str, market: str | None, start: datetime
) -> "pd.DataFrame | None":
    """One kline frame, sharing the app-wide nanhua gate: futures frames
    (the charted contract and the NH benchmarks alike) ride the same
    single-WebSocket cap as the chart's own OHLC fetch."""
    if market and market.startswith("cn_future"):
        with nanhua_fetch_gate():
            return get_kline(code, interval, market=market, start=start)
    return get_kline(code, interval, market=market, start=start)


def _fetch_benchmark_frame(
    code: str, interval: str, market: str, start: datetime
) -> "pd.DataFrame | None":
    """A benchmark index frame. HK/US benchmarks pin the tencent source:
    those domains' default chain leads with tdx, which returns an empty
    frame (without error) for index codes and truncates the chain before
    tencent — the backend that actually serves them — ever runs."""
    if market in _TENCENT_PINNED_MARKETS:
        return get_kline(code, interval, market=market, source="tencent", start=start)
    return _fetch_frame(code, interval, market, start)


#: The nanhua gateway serves at most one page of bars per request (~799),
#: but a page can be anchored to any ``end`` — deeper history is therefore
#: assembled by walking ``end`` backwards page by page. Four pages cover
#: every ladder window at any variety's density with room to spare (the
#: gateway's own history floor — ~1 month at 5m, ~2.5 months at 15m, days
#: at 1m — stops the walk first).
_FUTURES_FETCH_MAX_CHUNKS = 4


def _fetch_futures_intraday_frame(
    code: str, interval: str, market: str | None, start: datetime
) -> "pd.DataFrame | None":
    """Assemble a futures intraday frame across the gateway's one-page
    fetches: each page is anchored to its ``end``, so walking ``end`` from
    now back to *start* (or the history floor, whichever comes first)
    concatenates the pages into one frame. Every page rides the nanhua
    gate; adjacent pages overlap at their boundary bar, deduplicated here.
    """
    frames: list[pd.DataFrame] = []
    cursor: datetime | None = None
    for _ in range(_FUTURES_FETCH_MAX_CHUNKS):
        with nanhua_fetch_gate():
            df = get_kline(code, interval, market=market, start=start, end=cursor)
        if df is None or df.empty:
            break
        frames.append(df)
        earliest = df.index.min()
        if earliest <= start:
            break
        cursor = earliest
    if not frames:
        return None
    out = pd.concat(frames)
    return out[~out.index.duplicated(keep="last")].sort_index()


def _tencent_sanitized(df: pd.DataFrame, start: datetime) -> pd.DataFrame:
    """A tencent-sourced frame with its bars sorted and truncated to the
    fetch anchor. The backend occasionally prepends a stray listing-day bar
    to HK/US frames (observed: an AAPL daily frame leading with 2011-06-02
    ahead of 2026 bars) — sorting restores order and the anchor cut removes
    out-of-window strays. A copy, like the other frame transforms: cached
    frames keep their native shape.
    """
    out = df.copy().sort_index()
    return out[out.index >= start]


def _daily_normalized(df: pd.DataFrame) -> pd.DataFrame:
    """The frame with its index floored to midnight.

    Daily-family bars carry a time-of-day anchor that differs by backend —
    nanhua futures anchor at the 15:00 close, the equity index chain at
    midnight — but the RS join policy is common trading *dates*. A copy, not
    an in-place edit: cached frames serve many charts and must keep their
    native anchors. A no-op for intraday pairs, which join on their own
    canonicalization (see ``_minute_canonical``) or exact timestamps.
    """
    normalized = df.copy()
    normalized.index = normalized.index.normalize()
    return normalized


#: pandas offset aliases for the futures intraday ladder intervals.
_PANDAS_FREQ = {"5m": "5min", "15m": "15min", "30m": "30min", "60m": "60min", "2h": "2h"}


def _minute_canonical(df: pd.DataFrame, interval: str, *, cross_backend: bool) -> pd.DataFrame:
    """The frame with its index canonicalized for a futures intraday join.

    nanhua labels minute buckets differently per code family — contracts
    ≈ bucket-end−ε (ε up to ~1.5s, with session-close buckets a few hundred
    ms *past* the end), NH indices ≈ bucket-end−1min as exact whole
    minutes — and the free-chain index labels are the exact bucket end.
    Two join regimes (verified 2026-09-05, design D1):

    * ``cross_backend=False`` (nanhua↔nanhua: commodity vs NH family):
      floor to the minute — both label styles land in the bucket's final
      minute. Stamps that cross the bucket end floor one minute late and
      drop out of the join (a null, never a wrong pair).
    * ``cross_backend=True`` (nanhua contract ↔ free-chain parent index):
      normalize both sides to the interval bucket end — the contract side
      ceils ``(stamp − 1s)`` so past-the-end close buckets fold back into
      their own bucket, the free-chain side's exact-end labels ceil to
      themselves.

    A copy, like ``_daily_normalized``: cached frames keep native stamps.
    """
    out = df.copy()
    if cross_backend:
        guarded = out.index - pd.Timedelta(seconds=1)
        out.index = guarded.ceil(_PANDAS_FREQ[interval])
    else:
        out.index = out.index.floor("min")
    return out


def _trading_days(index: pd.DatetimeIndex) -> pd.Series:
    """The trading date each bar belongs to: a night-session bar (≥20:00)
    counts toward the following trading day (Thu 21:00 → Fri; a 02:30 bar
    already carries Friday's calendar date)."""
    normalized = pd.Series(index).dt.normalize()
    return (normalized + pd.Timedelta(days=1)).where(
        pd.Series(index).dt.hour >= 20, normalized
    )


def _calibrated_window(joined: pd.DataFrame, interval: str) -> int:
    """The futures intraday SMA window in the chart's own bars: the ladder's
    trading days times the joined pair's median bars per trading day — the
    variety's own session density (night sessions included), so a long-night
    metal and a day-session index future keep the same decision-timescale
    zero axis. Falls back to the equity ladder conversion when too little
    joined data survives to estimate a median."""
    per_day = _trading_days(joined.index).value_counts()
    if per_day.empty:
        return _FUTURES_NORM_DAYS[interval] * _BARS_PER_DAY[interval]
    return max(2, int(round(_FUTURES_NORM_DAYS[interval] * float(per_day.median()))))


def compute_rs_series(
    symbol: str,
    interval: str,
    market: str | None,
    benchmarks: list[str],
    window: int,
    payload_dates: list[str],
    stock_frame: pd.DataFrame | None = None,
) -> dict[str, list[float | None]]:
    """RS series per benchmark, spliced onto *payload_dates*.

    The pair's bars are fetched at *interval* (the daily family or an
    intraday ladder interval) so the window's norm matches the chart's
    timeframe. Each benchmark is fetched through the routing its catalogue
    entry's data market prescribes and fails soft: an unreachable index is
    skipped with a warning, never failing the chart. The stock frame is
    fetched once; if it cannot be fetched there is nothing to compute.

    Windows: an explicit positive *window* wins everywhere; otherwise the
    daily family and equity intraday use ``effective_window`` (annual norm /
    equity-session ladder), while futures intraday calibrates the ladder
    through the joined pair's own session density (``_calibrated_window``).
    """
    futures_intraday = market in FUTURES_DOMAINS and interval in _FUTURES_INTRADAY
    if not futures_intraday:
        window = effective_window(interval, window)
    deadline = time.monotonic() + _FETCH_BUDGET_SECONDS

    def budgeted(loader: Callable[[], pd.DataFrame | None], label: str):
        """Run *loader* under the per-request fetch budget (design D2).

        Over-budget fetches raise and degrade to the caller's
        omit-with-warning path; the abandoned worker thread finishes
        harmlessly in the background.
        """

        def run() -> pd.DataFrame | None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("rs_chart.budget_exceeded", stage=label)
                raise _BudgetExceededError(label)
            fut = _FETCH_EXECUTOR.submit(loader)
            try:
                return fut.result(timeout=max(remaining, 0.05))
            except _FutureTimeout:
                logger.warning("rs_chart.budget_exceeded", stage=label)
                fut.cancel()  # a running fetch cannot be cancelled; abandoned
                raise _BudgetExceededError(label) from None

        return run
    start = _fetch_start(interval, window, payload_dates, market)
    dates_idx = pd.to_datetime(payload_dates)
    bench_markets = _benchmark_markets(benchmarks)

    def fetch(code: str, m: str | None) -> "pd.DataFrame | None":
        # Futures intraday needs the page-assembling fetch (the one-page cap
        # cannot cover the ladder window); every other path fetches whole.
        if futures_intraday and m and m.startswith("cn_future"):
            return _fetch_futures_intraday_frame(code, interval, m, start)
        return _fetch_frame(code, interval, m, start)

    def fetch_bench(code: str, m: str) -> "pd.DataFrame | None":
        # Benchmarks route by their catalogue market, with the HK/US families
        # pinned to the source that serves them (see _fetch_benchmark_frame).
        if futures_intraday and m.startswith("cn_future"):
            return _fetch_futures_intraday_frame(code, interval, m, start)
        return _fetch_benchmark_frame(code, interval, m, start)

    # Daily-family joins run on midnight-canonical dates (see
    # ``_daily_normalized``); futures intraday joins on minute-canonicalized
    # buckets (``_minute_canonical``); the splice target follows the same
    # policy as the pair's join.
    daily = interval in _DAILY_FAMILY
    if daily:
        dates_idx = dates_idx.normalize()

    stock_df: pd.DataFrame | None = stock_frame
    if stock_df is not None and (
        stock_df.empty or stock_df.index[0].normalize() > start
    ):
        # A preloaded frame shallower than the warmup anchor cannot serve
        # the window — fetch at depth instead.
        stock_df = None
    out: dict[str, list[float | None]] = {}
    for bench in benchmarks:
        bench_market = bench_markets[bench]
        try:
            bench_df = _cached_frame(
                ("bench", bench, bench_market, interval, start.date()),
                budgeted(
                    lambda b=bench, m=bench_market: fetch_bench(b, m),
                    f"benchmark:{bench}",
                ),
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
                    budgeted(lambda: fetch(symbol, market), f"stock:{symbol}"),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("rs_chart.stock_failed", symbol=symbol, error=str(exc))
                return {}
            if stock_df is None or stock_df.empty:
                logger.warning("rs_chart.stock_no_data", symbol=symbol)
                return {}
        pair_stock, pair_bench, join_dates = stock_df, bench_df, dates_idx
        win = int(window)
        if daily:
            if market in _TENCENT_PINNED_MARKETS:
                pair_stock = _tencent_sanitized(pair_stock, start)
            if bench_market in _TENCENT_PINNED_MARKETS:
                pair_bench = _tencent_sanitized(pair_bench, start)
            pair_stock = _daily_normalized(pair_stock)
            pair_bench = _daily_normalized(pair_bench)
        elif futures_intraday:
            cross = bench_market != "cn_future_index"
            pair_stock = _minute_canonical(pair_stock, interval, cross_backend=cross)
            pair_bench = _minute_canonical(pair_bench, interval, cross_backend=cross)
            join_dates = _minute_canonical(
                pd.DataFrame(index=dates_idx), interval, cross_backend=cross
            ).index
        if futures_intraday and not window:
            joined = align_dates(pair_stock, pair_bench)
            if joined.empty:
                frame = None
            else:
                win = _calibrated_window(joined, interval)
                frame = compute_rs(joined["stock"], joined["bench"], win)
        else:
            frame = rs_series(pair_stock, pair_bench, win)
        if frame is None or frame.empty:
            continue
        aligned = frame["rs"].reindex(join_dates)
        values = [None if pd.isna(v) else round(float(v), 4) for v in aligned]
        # A series that never fills within the view (window longer than the
        # pair's whole history — e.g. a legacy config asking for 260 monthly
        # bars) carries no information and would only render an empty pane.
        if all(v is None for v in values):
            logger.warning(
                "rs_chart.window_unfilled",
                benchmark=bench,
                window=win,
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
    stock_df: pd.DataFrame | None = None,
) -> None:
    """Attach RS series to *payload* in place; a no-op when out of domain.

    Gates: RS is offered for RS-domain instruments — A-share equities, CN
    ETFs, and sector boards (any 板块 domain, name or numeric code) — on
    the daily family (annual norm) and the six intraday intervals (the
    interval-matched norm ladder — a distinct semantic family whose values
    are not comparable with the daily family's), for futures contracts
    (any futures domain) on the daily family plus the intraday ladder minus
    1m, and for Hong Kong / US equities on the daily family only (no free
    source serves their markets' index intraday bars); bond-futures
    varieties have no applicable benchmark and degrade to a pane-less
    chart. Any unexpected failure inside degrades to "no RS series" with a
    warning — the chart itself must never fail because of RS.
    """
    if not rs_will_attach(symbol, market, interval, rs) or not payload.dates:
        return
    try:
        benchmarks = resolve_benchmarks(symbol, rs.benchmarks, market)
        series = (
            # The raw requested window: compute_rs_series resolves it per
            # family (explicit > calibrated futures ladder > interval default).
            compute_rs_series(
                symbol,
                interval,
                market,
                benchmarks,
                rs.window,
                payload.dates,
                stock_frame=stock_df,
            )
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
