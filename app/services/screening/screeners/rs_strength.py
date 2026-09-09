"""Relative-strength (相对强度) screening condition.

The book's cross-sectional use of RS: rank the universe by who is beating
the index. The RS value is the chart pane's — ``(ratio / SMA_norm(ratio)
− 1) × 100`` against a single benchmark chosen per run (default 中证全指,
one yardstick so values are comparable and rankable across instruments) —
computed by the same shared core and the same norm constants the chart
uses (``effective_window``: 84/260/52/12 bars on 2h/1d/1w/1M), plus a
20-bar lookback for the delta field. Bounds filter on the signed
consecutive-days value (inclusive, like every screener) — how long the
RS has held its current side of zero, price_ma-style — with rs_now and
rs_delta_20 kept in the snapshot as reference fields; no threshold is
baked in.
"""

from __future__ import annotations

from typing import Any, ClassVar, Literal

import pandas as pd
from pydantic import BaseModel

from app.services.analysis.relative_strength import rs_series_at
from app.services.kline.relative_strength import effective_window
from app.services.screening.registry import registry
from app.services.screening.screener import ScreenContext, ScreenHit, bars_to_days

#: The benchmark picker's options — the RS benchmark catalogue's CN-index
#: entries (seeded idempotently at startup; see the relative-strength
#: spec). All fetch under the catalogue's ``cn_index`` market.
_BENCHMARK_OPTIONS = (
    ("000985", "中证全指"),
    ("000300", "沪深300"),
    ("000905", "中证500"),
    ("000852", "中证1000"),
    ("932000", "中证2000"),
    ("000688", "科创50"),
    ("399673", "创业50"),
    ("000680", "科创综指"),
    ("399102", "创业板综"),
    ("899050", "北证50"),
)
_BENCHMARK_CODES = tuple(code for code, _label in _BENCHMARK_OPTIONS)
_DefaultBenchmark = Literal[_BENCHMARK_CODES]  # type: ignore[valid-type]

#: The rs_delta_20 field's lookback, in bars of the run's frequency.
_DELTA_LOOKBACK = 20


class RsStrengthParams(BaseModel):
    model_config = {"frozen": True}

    # The single benchmark the whole run measures against — a Literal over
    # the catalogue's CN-index codes so the catalog API serves a dropdown.
    benchmark: _DefaultBenchmark = "000985"
    # Optional inclusive bounds on rs_now. ``None`` means unbounded on
    # that side, so leaving both empty lists every instrument ranked by RS.
    min_value: float | None = None
    max_value: float | None = None


class RsStrengthScreener:
    name: ClassVar[str] = "rs_strength"
    label: ClassVar[str] = "相对强度天数"
    description: ClassVar[str] = (
        "统计相对强度(RS,股价相对基准指数默认中证全指的曼斯菲尔德值)连续"
        "站在零轴同一侧的天数:连续跑赢大盘为正、连续跑输为负,按天数从大到"
        "小排序。可填写数值区间筛选,不填则列出全部。范数与K线图RS面板一致"
        "(2h/日线/周线/月线=84/260/52/12)。"
    )
    params_model: ClassVar[type[BaseModel]] = RsStrengthParams
    #: The deepest norm (daily 260) plus the delta lookback.
    min_bars: ClassVar[int] = 260 + _DELTA_LOOKBACK
    param_ui: ClassVar[dict] = {
        "benchmark": {
            "label": "基准指数",
            "options": [
                {"value": code, "label": label} for code, label in _BENCHMARK_OPTIONS
            ],
        },
        "min_value": {"label": "下限 (天)", "help": "连续天数下限（跑赢为正、跑输为负），留空不限制"},
        "max_value": {"label": "上限 (天)", "help": "连续天数上限，留空不限制"},
    }

    def required_bars(self, params: RsStrengthParams, freq: str = "1d") -> int:
        # The run's frame must warm the norm plus the delta lookback.
        return effective_window(freq, 0) + _DELTA_LOOKBACK

    def reference_frames(self, params: RsStrengthParams) -> list[tuple[str, str | None]]:
        # One benchmark frame per frequency, prefetched once per run and
        # shared by every instrument's evaluation (the reference_frames hook).
        return [(params.benchmark, "cn_index")]

    def evaluate(
        self,
        df: pd.DataFrame,
        params: RsStrengthParams,
        freq: str = "1d",
        context: ScreenContext | None = None,
    ) -> ScreenHit | None:
        bench = context.frame(params.benchmark, "cn_index", freq) if context else None
        if bench is None or bench.empty:
            # Benchmark unavailable at this frequency: no hit for this
            # instrument, never a run failure.
            return None
        norm = effective_window(freq, 0)
        series = rs_series_at(df, bench, norm, freq)
        if series is None:
            return None
        rs = series["rs"].dropna()
        if len(rs) < _DELTA_LOOKBACK + 1:
            # History cannot fill the norm (or barely does): no hit.
            return None

        rs_now = float(rs.iloc[-1])
        rs_delta = float(rs_now - rs.iloc[-1 - _DELTA_LOOKBACK])

        # Consecutive bars on the current side of zero (>= 0 counts as the
        # winning side), and how long ago the last crossing was.
        signs = (rs >= 0).tolist()
        streak_bars = 0
        for flag in reversed(signs):
            if flag == signs[-1]:
                streak_bars += 1
            else:
                break
        sign = 1 if signs[-1] else -1
        # The score axis, price_ma-style: the streak in (fractional) trading
        # days, signed by the side — persistence, not the RS level itself.
        days = sign * bars_to_days(streak_bars, freq)
        if params.min_value is not None and days < params.min_value:
            return None
        if params.max_value is not None and days > params.max_value:
            return None

        cross_ago = len(signs)
        for i in range(len(signs) - 1, 0, -1):
            if signs[i] != signs[i - 1]:
                cross_ago = len(signs) - i
                break

        snapshot: dict[str, Any] = {
            "days": days,
            "rs_now": round(rs_now, 4),
            "rs_delta_20": round(rs_delta, 4),
            "cross_ago": cross_ago,
            "benchmark": params.benchmark,
            "norm": norm,
        }
        return ScreenHit(score=days, snapshot=snapshot)


registry.register(RsStrengthScreener())
