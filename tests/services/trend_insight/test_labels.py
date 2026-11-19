"""label() on synthetic series and on hand-built frames (§6.5)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.services.trend_insight import TrendFrame, bars_from_kline, compute, label, resolve_profile
from app.services.trend_insight.frame import FIELDS
from tests.services.trend_insight.helpers import kline, load_bars, noisy

PROFILE = resolve_profile("default")


def _labels(closes):
    return label(compute(bars_from_kline(kline(closes)), PROFILE))


def test_steady_rise_and_fall():
    up = _labels(noisy(300, 0.004, seed=1))
    assert up.direction == "up" and up.regime_bars >= 1
    assert set(up.confirm) == {"eff20", "rsrs20"}
    down = _labels(noisy(300, -0.004, seed=2))
    assert down.direction == "down"


def test_v_shape_is_short_up_long_down():
    closes = np.concatenate([np.geomspace(100, 50, 200), np.geomspace(50, 58, 16)[1:]])
    assert _labels(closes).direction == "short_up_long_down"


def test_rise_then_drop_is_short_down_long_up():
    closes = np.concatenate([np.geomspace(50, 100, 200), np.geomspace(100, 88, 16)[1:]])
    assert _labels(closes).direction == "short_down_long_up"


def test_new_high_on_fading_score_is_bearish_divergence():
    closes = np.concatenate([np.geomspace(50, 100, 200), np.geomspace(100, 100.5, 25)[1:]])
    lab = _labels(closes)
    assert lab.direction == "up" and lab.divergence == "bearish"
    assert any("顶背离" in r for r in lab.reasons)


def test_new_low_on_easing_score_is_bullish_divergence():
    closes = np.concatenate([np.geomspace(100, 50, 200), np.geomspace(50, 49.75, 25)[1:]])
    lab = _labels(closes)
    assert lab.direction == "down" and lab.divergence == "bullish"


def test_short_history_is_unknown():
    lab = _labels(np.geomspace(10, 11, 30))
    assert lab.direction == "unknown" and lab.strength == "unknown" and lab.divergence == "unknown"
    assert lab.regime_bars is not None                       # slope20 already exists
    assert lab.confirm["rsrs20"] == 0                         # NaN confirm -> 0


# ------------------------------------------------------------------ hand-built frames


def _frame(short, long_, *, pct=None, close=None) -> TrendFrame:
    size = len(short)
    cols = {}
    for ind in PROFILE.indicators:
        vals = {"slope20": short, "slope60": long_}.get(ind.key, np.ones(size))
        cols.update({(ind.key, "value"): np.asarray(vals, float),
                     (ind.key, "pct"): np.full(size, np.nan) if pct is None or ind.key != "slope20"
                     else np.asarray(pct, float),
                     (ind.key, "pct_n"): np.full(size, 250.0),
                     (ind.key, "chg"): np.full(size, np.nan),
                     (ind.key, "streak"): np.arange(1, size + 1, dtype=float)})
    cols[("_", "close")] = np.arange(1, size + 1, dtype=float) if close is None else np.asarray(close, float)
    data = pd.DataFrame(cols, index=pd.bdate_range("2024-01-01", periods=size))
    data.columns = pd.MultiIndex.from_tuples(list(cols))
    return TrendFrame(PROFILE, data)


def test_compute_output_matches_the_field_contract_used_here():
    real = compute(bars_from_kline(kline(noisy(80, 0.002))), PROFILE)
    expected = {(ind.key, f) for ind in PROFILE.indicators for f in FIELDS} | {("_", "close")}
    assert set(real.data.columns) == expected
    assert set(_frame([1.0] * 3, [1.0] * 3).data.columns) == expected


@pytest.mark.parametrize("s,lg,expected", [
    (1, 1, "up"), (0, 0, "down"), (-1, 0, "down"), (1, 0, "short_up_long_down"),
    (0, 2, "short_down_long_up"), (np.nan, 1, "unknown"), (np.inf, 1, "up"),
])
def test_direction_quadrants_zero_counts_as_not_rising(s, lg, expected):
    assert label(_frame([s] * 3, [lg] * 3)).direction == expected


@pytest.mark.parametrize("p,expected", [(0.2, "weak"), (0.21, "normal"), (0.79, "normal"),
                                        (0.8, "strong"), (np.nan, "unknown")])
def test_strength_bands_on_percentile_only(p, expected):
    assert label(_frame([1.0] * 3, [1.0] * 3, pct=[0.5, 0.5, p])).strength == expected


def test_divergence_needs_full_lookback_without_nan():
    L = PROFILE.divergence_lookback
    short = np.full(L + 1, 2.0)
    close = np.arange(1, L + 2, dtype=float)
    assert label(_frame(short, short, close=close)).divergence == "none"
    short[-1] = 1.0
    assert label(_frame(short, short, close=close)).divergence == "bearish"
    assert label(_frame(short, short, close=close), at=L - 1).divergence == "unknown"
    short[3] = np.nan
    assert label(_frame(short, short, close=close)).divergence == "unknown"


def test_at_out_of_range():
    with pytest.raises(IndexError):
        label(_frame([1.0] * 3, [1.0] * 3), at=3)


@pytest.mark.parametrize("short,long_,changed,flipped", [
    ([np.nan, np.nan, 1.0], [1.0] * 3, False, False),        # first short value: regime starts, no change
    ([1.0, np.nan, 1.0], [1.0] * 3, False, False),            # recovery after a NaN gap
    ([1.0, 1.0, 1.0], [-1.0, -1.0, 1.0], True, False),        # only the long slope changed side
    ([1.0, 1.0, -1.0], [1.0] * 3, True, True),                # the short slope changed side
    ([1.0, 1.0, 0.0], [1.0] * 3, True, True),                 # zero sides with "not rising"
    ([1.0, 1.0, 2.0], [1.0] * 3, False, False),
    ([1.0, 1.0, 1.0], [1.0, 1.0, np.nan], False, False),     # current direction unknown
])
def test_direction_changed_compares_two_known_directions(short, long_, changed, flipped):
    lab = label(_frame(short, long_))
    assert (lab.direction_changed, lab.short_flipped) == (changed, flipped)
    assert lab.to_jsonable()["direction_changed"] is changed
    assert any("方向较上一根改变" in r for r in lab.reasons) is changed
    assert not any("刚翻转" in r for r in lab.reasons)


async def test_rules_headline_mentions_a_change_only_when_it_happened():
    from app.services.trend_insight import RulesSummarizer, Subject, make_brief

    for short, changed in (([np.nan, np.nan, 1.0], False), ([1.0, 1.0, -1.0], True)):
        frame = _frame(short, [1.0] * 3)
        brief = make_brief(frame, label(frame), subject=Subject("x"))
        assert ("方向较上一根改变" in (await RulesSummarizer().summarize(brief)).headline) is changed


def _conclusions(brief) -> list[str]:
    lines = brief.to_prompt().splitlines()
    start = lines.index("确定性结论（规则计算，不可改判）：")
    return lines[start + 1:lines.index("依据：")]


@pytest.mark.parametrize("short,long_,state", [
    ([np.nan, np.nan, 1.0], [1.0] * 3, "incomparable"),       # first valid value
    ([1.0, np.nan, 1.0], [1.0] * 3, "incomparable"),          # NaN recovery
    ([1.0, 1.0, 1.0], [1.0, 1.0, np.nan], "incomparable"),    # current unknown
    ([1.0, 1.0, 2.0], [1.0] * 3, "unchanged"),
    ([1.0, 1.0, -1.0], [1.0] * 3, "changed"),
])
def test_prompt_states_direction_change_in_three_states(short, long_, state):
    from app.services.trend_insight import Subject, make_brief

    frame = _frame(short, long_)
    lab = label(frame)
    assert lab.direction_change == state
    text = {"changed": "改变", "unchanged": "未改变", "incomparable": "无法比较（前一根或本根方向未知）"}[state]
    assert f"- 方向较上一根：{text}" in _conclusions(make_brief(frame, lab, subject=Subject("x")))


def test_prompt_snapshot_first_valid_and_nan_recovery():
    from app.services.trend_insight import Subject, make_brief

    real = compute(bars_from_kline(load_bars()), PROFILE)
    first = label(real, at=59)
    assert (first.previous_direction, first.direction) == ("unknown", "short_up_long_down")
    assert _conclusions(make_brief(real, first, subject=Subject("x"), at=59))[:3] == [
        "- 方向：short_up_long_down（短期向上、长期不向上）",
        "- 方向较上一根：无法比较（前一根或本根方向未知）",
        f"- 短期指标同侧持续：{first.regime_bars} 根",
    ]
    frame = _frame([1.0, np.nan, 1.0], [1.0] * 3)
    assert _conclusions(make_brief(frame, label(frame), subject=Subject("x"))) == [
        "- 方向：up（向上（短期、长期均向上））",
        "- 方向较上一根：无法比较（前一根或本根方向未知）",
        "- 短期指标同侧持续：3 根",
        "- 强弱：unknown（未知）",
        "- 背离：unknown（未知，回看 20 根）",
    ]


def test_divergence_is_unknown_on_non_finite_inputs():
    from app.services.trend_insight.labels import _divergence

    close = np.array([1.0, 2.0, 3.0, 4.0])
    assert _divergence(close, np.array([1.0, 2.0, 1.0, 0.5]), 3, 3) == "bearish"
    assert _divergence(close, np.array([1.0, np.inf, 1.0, 0.5]), 3, 3) == "unknown"
    assert _divergence(close, np.array([1.0, 2.0, 1.0, -np.inf]), 3, 3) == "unknown"
