"""Objective labels of one trend-frame row: direction (and whether it changed), regime age,
divergence, strength.

Raw scorer values are only read by sign (zero sides with "not rising"); thresholds live on the
percentile alone (``profile.strength_bands``). A label whose inputs hold NaN is ``unknown``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

import numpy as np

from app.services.trend_insight.frame import TrendFrame, num_str, pct100, round_sig

Direction = Literal["up", "down", "short_up_long_down", "short_down_long_up", "unknown"]
Divergence = Literal["bearish", "bullish", "none", "unknown"]
Strength = Literal["strong", "normal", "weak", "unknown"]

DIRECTION_TEXT: Mapping[str, str] = {
    "up": "向上（短期、长期均向上）",
    "down": "向下（短期、长期均不向上）",
    "short_up_long_down": "短期向上、长期不向上",
    "short_down_long_up": "短期不向上、长期向上",
    "unknown": "无法判断（数据不足）",
}
STRENGTH_TEXT: Mapping[str, str] = {"strong": "偏强", "normal": "中性", "weak": "偏弱", "unknown": "未知"}
DIVERGENCE_TEXT: Mapping[str, str] = {"bearish": "顶背离", "bullish": "底背离", "none": "无", "unknown": "未知"}
DIRECTION_CHANGE_TEXT: Mapping[str, str] = {
    "changed": "改变", "unchanged": "未改变", "incomparable": "无法比较（前一根或本根方向未知）",
}


@dataclass(frozen=True)
class Labels:
    direction: Direction
    confirm: Mapping[str, int]
    #: Bars the short indicator has stayed on its current side (> 0 vs <= 0). Restarts at 1 on a
    #: side change but also on its first value or after a NaN gap — not a direction-change signal.
    regime_bars: int | None
    divergence: Divergence
    strength: Strength
    reasons: tuple[str, ...]
    #: The previous bar had a known direction different from this bar's known direction.
    direction_changed: bool = False
    #: The short indicator changed side between two adjacent valid values (previous vs this bar).
    short_flipped: bool = False
    #: Direction of the previous bar (``unknown`` before the first row or without values).
    previous_direction: Direction = "unknown"

    @property
    def direction_change(self) -> Literal["changed", "unchanged", "incomparable"]:
        """Three-state reading of :attr:`direction_changed`: ``incomparable`` when either the
        previous or this bar's direction is unknown (first value, NaN recovery)."""
        if "unknown" in (self.direction, self.previous_direction):
            return "incomparable"
        return "changed" if self.direction_changed else "unchanged"

    def to_jsonable(self) -> dict:
        return {
            "direction": self.direction,
            "direction_changed": self.direction_changed,
            "short_flipped": self.short_flipped,
            "confirm": dict(self.confirm),
            "regime_bars": self.regime_bars,
            "divergence": self.divergence,
            "strength": self.strength,
            "reasons": list(self.reasons),
        }


def _index(frame: TrendFrame, at: int) -> int:
    size = len(frame)
    i = at + size if at < 0 else at
    if not 0 <= i < size:
        raise IndexError(f"row {at} outside a trend frame of {size} rows")
    return i


def _direction(s: float, lg: float) -> Direction:
    if math.isnan(s) or math.isnan(lg):
        return "unknown"
    if s > 0:
        return "up" if lg > 0 else "short_up_long_down"
    return "short_down_long_up" if lg > 0 else "down"


def _divergence(close: np.ndarray, short: np.ndarray, i: int, lookback: int) -> Divergence:
    if i < lookback:
        return "unknown"
    prev_c, prev_s = close[i - lookback:i], short[i - lookback:i]
    if not (np.isfinite(prev_c).all() and np.isfinite(prev_s).all()
            and math.isfinite(close[i]) and math.isfinite(short[i])):
        return "unknown"
    bearish = close[i] >= prev_c.max() and short[i] < prev_s.max()
    bullish = close[i] <= prev_c.min() and short[i] > prev_s.min()
    if bearish and not bullish:
        return "bearish"
    if bullish and not bearish:
        return "bullish"
    return "none"


def _strength(p: float, bands: tuple[float, float]) -> Strength:
    if math.isnan(p):
        return "unknown"
    if p >= bands[1]:
        return "strong"
    if p <= bands[0]:
        return "weak"
    return "normal"


def _side(v: float) -> str:
    return "为正" if v > 0 else "不为正"


def label(frame: TrendFrame, at: int = -1) -> Labels:
    """Labels of row ``at``, reading only rows ``<= at``."""
    i = _index(frame, at)
    prof = frame.profile
    short, long_ = prof.short, prof.long
    sv, lv = frame.column(short.key, "value"), frame.column(long_.key, "value")
    s, lg = sv[i], lv[i]
    direction = _direction(s, lg)
    previous = _direction(sv[i - 1], lv[i - 1]) if i > 0 else "unknown"
    changed = "unknown" not in (direction, previous) and direction != previous
    flipped = i > 0 and not (math.isnan(s) or math.isnan(sv[i - 1])) and (s > 0) != (sv[i - 1] > 0)
    reasons: list[str] = []
    if direction == "unknown":
        reasons.append(f"{short.display}或{long_.display}无值，方向无法判断")
    else:
        reasons.append(
            f"{short.display}={num_str(round_sig(s))}（{_side(s)}），"
            f"{long_.display}={num_str(round_sig(lg))}（{_side(lg)}），方向{DIRECTION_TEXT[direction]}"
        )
    if changed:
        reasons.append(f"方向较上一根改变：由{DIRECTION_TEXT[previous]}转为{DIRECTION_TEXT[direction]}")

    streak = frame.column(short.key, "streak")[i]
    regime = None if math.isnan(streak) else int(streak)
    if regime is not None:
        turn = "（上一根在另一侧，本根换侧）" if flipped else ""
        reasons.append(f"{short.display}已连续 {regime} 根{_side(s)}{turn}")

    p = frame.column(short.key, "pct")[i]
    strength = _strength(p, prof.strength_bands)
    if strength != "unknown":
        n = int(frame.column(short.key, "pct_n")[i])
        reasons.append(
            f"{short.display}处于自身近 {n} 根的 {pct100(p)} 分位，强弱{STRENGTH_TEXT[strength]}"
        )

    lookback = prof.divergence_lookback
    divergence = _divergence(frame.close, sv, i, lookback)
    if divergence == "bearish":
        reasons.append(f"收盘价不低于此前 {lookback} 根最高收盘，但{short.display}低于其间高点：顶背离")
    elif divergence == "bullish":
        reasons.append(f"收盘价不高于此前 {lookback} 根最低收盘，但{short.display}高于其间低点：底背离")

    confirm: dict[str, int] = {}
    for ind in prof.confirms:
        v = frame.column(ind.key, "value")[i]
        if math.isnan(v):
            confirm[ind.key] = 0
            reasons.append(f"{ind.display}无值")
        else:
            confirm[ind.key] = 1 if v > 0 else (-1 if v < 0 else 0)
            reasons.append(f"{ind.display}={num_str(round_sig(v))}（{_side(v)}，仅佐证不投票）")

    return Labels(
        direction=direction,
        confirm=confirm,
        regime_bars=regime,
        divergence=divergence,
        strength=strength,
        reasons=tuple(reasons),
        direction_changed=changed,
        short_flipped=bool(flipped),
        previous_direction=previous,
    )

