"""Market-data provider over the ``core-data`` library (tickflow backend).

Plain instrument codes (e.g. ``"588000"``) are passed straight through;
``core-data`` resolves them to backend symbols internally. Per-code failures are
reported as ``skipped`` rather than raised, so one bad code never fails a run.
"""

from __future__ import annotations

import math
import warnings
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Callable, Protocol

import pandas as pd

from core_data import Adjust, Frequency, batch_klines

from app.core.timing import log_timing

# Calendar days spanned by a single bar of each supported frequency. Trading
# days are sparser than calendar days (weekends/holidays), so these are kept
# generous so clustered holidays (Spring Festival / National Day) still yield
# enough bars to satisfy ``min_bars``. Intraday bars use a small per-bar span;
# the ``_MIN_LOOKBACK_DAYS`` floor still guarantees a wide enough window.
_CALENDAR_DAYS_PER_BAR: dict[str, float] = {
    Frequency.MINUTE_1.value: 0.02,
    Frequency.MINUTE_5.value: 0.05,
    Frequency.MINUTE_15.value: 0.15,
    Frequency.MINUTE_30.value: 0.3,
    Frequency.MINUTE_60.value: 0.6,
    Frequency.HOUR_2.value: 1.0,
    Frequency.DAILY.value: 2.0,
    Frequency.WEEKLY.value: 7.5,
    Frequency.MONTHLY.value: 31.0,
}
#: Frequencies the screening pipeline supports, in display order.
SUPPORTED_FREQUENCIES: tuple[str, ...] = (
    Frequency.MINUTE_1.value,
    Frequency.MINUTE_5.value,
    Frequency.MINUTE_15.value,
    Frequency.MINUTE_30.value,
    Frequency.MINUTE_60.value,
    Frequency.HOUR_2.value,
    Frequency.DAILY.value,
    Frequency.WEEKLY.value,
    Frequency.MONTHLY.value,
)
_MIN_LOOKBACK_DAYS = 30
#: Backend serving futures (cn_future*) market domains.
_FUTURES_SOURCE = "nanhua"


class _BatchFetch(Protocol):
    def __call__(
        self,
        codes: list[str],
        *,
        freq: str,
        start: datetime,
        adjust: str,
        source: str,
        market: str | None = None,
    ) -> dict[str, pd.DataFrame]: ...


def _default_batch_fetch(
    codes: list[str],
    *,
    freq: str,
    start: datetime,
    adjust: str,
    source: str,
    market: str | None = None,
) -> dict[str, pd.DataFrame]:
    return batch_klines(
        codes, freq=freq, start=start, adjust=adjust, source=source, market=market
    )


class MarketDataProvider:
    """Fetch daily, forward-adjusted OHLCV for a batch of plain codes."""

    def __init__(
        self,
        source: str = "tickflow",
        adjust: str = Adjust.FORWARD,
        freq: str = Frequency.DAILY.value,
        fetch: _BatchFetch | None = None,
    ) -> None:
        self._source = source
        self._adjust = adjust
        self._freq = freq
        self._fetch: _BatchFetch | Callable = fetch or _default_batch_fetch

    def _lookback_start(self, min_bars: int, freq: str) -> datetime:
        per_bar = _CALENDAR_DAYS_PER_BAR.get(freq, _CALENDAR_DAYS_PER_BAR[Frequency.DAILY.value])
        days = max(_MIN_LOOKBACK_DAYS, math.ceil(min_bars * per_bar))
        return datetime.now() - timedelta(days=days)

    def _source_for_market(self, market: str | None) -> str:
        """Route futures (cn_future*) domains to nanhua; everything else default."""
        if market and market.startswith("cn_future"):
            return _FUTURES_SOURCE
        return self._source

    def fetch(
        self,
        codes: list[str],
        min_bars: int = 60,
        freq: str | None = None,
        *,
        markets: Mapping[str, str] | None = None,
    ) -> tuple[dict[str, pd.DataFrame], list[str]]:
        """Return ``(data, skipped)``.

        ``data`` maps code -> OHLCV DataFrame for codes that resolved with data;
        ``skipped`` lists codes that produced no data. ``freq`` overrides the
        instance default (e.g. ``"1w"`` for weekly bars).

        ``markets`` optionally maps a code to its market domain (e.g.
        ``"cn_future_index"``). Codes are grouped by ``(market, source)`` and one
        batch is issued per group, so a mixed futures + equity request is split to
        the right backend and merged. Codes absent from ``markets`` use the default
        source with no market hint.
        """
        if not codes:
            return {}, []

        freq = freq or self._freq
        start = self._lookback_start(min_bars, freq)
        markets = markets or {}

        # Group codes by (market, source) so each backend gets one batch.
        groups: dict[tuple[str | None, str], list[str]] = {}
        for code in codes:
            market = markets.get(code)
            key = (market, self._source_for_market(market))
            groups.setdefault(key, []).append(code)

        data: dict[str, pd.DataFrame] = {}
        with warnings.catch_warnings():
            # core-data warns-and-skips failed codes; we surface them as skipped.
            warnings.simplefilter("ignore")
            with log_timing("core_data.fetch", threshold_ms=0, codes=len(codes), freq=freq):
                for (market, source), group_codes in groups.items():
                    part = self._fetch(
                        list(group_codes),
                        freq=freq,
                        start=start,
                        adjust=self._adjust,
                        source=source,
                        market=market,
                    )
                    data.update(part)

        data = {code: df for code, df in data.items() if df is not None and not df.empty}
        skipped = [code for code in codes if code not in data]
        return data, skipped
