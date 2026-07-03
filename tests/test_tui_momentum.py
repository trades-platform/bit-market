"""Headless unit tests for the pure 1min momentum logic (``tui/momentum.py``).

No Textual, no core_ti, no network — these pin the composite formula, the
asymmetric N-bar badge detector, and the strip renderer against the design's
fixed weights and the spec's scenarios.
"""

from __future__ import annotations

from rich.text import Text

from tui import momentum as M


def _plain(markup: str) -> str:
    return Text.from_markup(markup).plain


# --- composite_scores -------------------------------------------------------

def test_all_bullish_bar_scores_plus_five():
    # close > ma60, golden cross, both angles up -> every factor votes +1.
    close = [11.0, 11.0]
    ma60 = [10.0, 10.0]
    cross = [1.0, 1.0]
    a20 = [0.5, 0.5]
    a60 = [0.5, 0.5]
    assert M.composite_scores(close, ma60, cross, a20, a60) == [5.0, 5.0]


def test_all_bearish_bar_scores_minus_five():
    close = [9.0, 9.0]
    ma60 = [10.0, 10.0]
    cross = [-1.0, -1.0]
    a20 = [-0.5, -0.5]
    a60 = [-0.5, -0.5]
    assert M.composite_scores(close, ma60, cross, a20, a60) == [-5.0, -5.0]


def test_partial_alignment_reflects_early_turn_stage():
    # MA20 angle + cross bullish; MA60 position + MA60 angle still bearish.
    # 1.0*(−1) + 1.5*(+1) + 2.0*(−1) + 0.5*(+1) = −1.0  (structure unconfirmed)
    close = [9.0]
    ma60 = [10.0]
    cross = [1.0]
    a20 = [0.5]
    a60 = [-0.5]
    assert M.composite_scores(close, ma60, cross, a20, a60) == [-1.0]


def test_not_warmed_factor_votes_neutral():
    # MA60 angle NaN (warmup) -> a60 votes 0, so it drops out of the sum.
    close = [11.0]
    ma60 = [10.0]
    cross = [1.0]
    a20 = [0.5]
    a60 = [float("nan")]
    # 1.0*(+1) + 1.5*(+1) + 2.0*0 + 0.5*(+1) = 3.0
    assert M.composite_scores(close, ma60, cross, a20, a60) == [3.0]


def test_factor_votes_align_by_index_and_sign():
    votes = M.factor_votes(
        [9.0, 11.0],
        [10.0, 10.0],
        [-1.0, 1.0],
        [-0.5, 0.5],
        [0.5, -0.5],
    )
    assert votes == {"pos": [-1, 1], "cross": [-1, 1], "a20": [-1, 1], "a60": [1, -1]}


# --- pos ATR dead-band -------------------------------------------------------

def test_pos_within_atr_band_votes_neutral():
    # close 0.1 above ma60 with ATR 1.0 -> |diff|=0.1 <= 0.15*1.0 -> pos neutral.
    votes = M.factor_votes(
        close=[10.1],
        ma60=[10.0],
        cross_state=[1.0],
        ma20_angle=[0.5],
        ma60_angle=[0.5],
        atr=[1.0],
    )
    assert votes["pos"] == [0]
    # The other factors are unaffected by the band.
    assert votes["cross"] == [1] and votes["a20"] == [1] and votes["a60"] == [1]


def test_pos_outside_atr_band_keeps_sign():
    # close 0.5 above ma60 with ATR 1.0 -> 0.5 > 0.15 -> decisive break, pos +1.
    votes = M.factor_votes(
        close=[10.5],
        ma60=[10.0],
        cross_state=[1.0],
        ma20_angle=[0.5],
        ma60_angle=[0.5],
        atr=[1.0],
    )
    assert votes["pos"] == [1]


def test_pos_band_disabled_without_atr():
    # No atr series -> bare sign, a tiny poke across the line still votes.
    votes = M.factor_votes([10.01], [10.0], [1.0], [0.5], [0.5])
    assert votes["pos"] == [1]


def test_pos_band_ignored_when_atr_nonpositive_or_nan():
    # ATR 0 / NaN can't form a band -> fall back to the bare sign.
    assert M.factor_votes([10.05], [10.0], [1.0], [0.5], [0.5], atr=[0.0])["pos"] == [1]
    assert M.factor_votes(
        [10.05], [10.0], [1.0], [0.5], [0.5], atr=[float("nan")]
    )["pos"] == [1]


def test_composite_forwards_atr_band_to_pos():
    # With the band active pos drops out: 1.5*cross + 2.0*a60 + 0.5*a20 = 4.0.
    scores = M.composite_scores(
        [10.1], [10.0], [1.0], [0.5], [0.5], atr=[1.0]
    )
    assert scores == [4.0]


# --- badge (asymmetric, N-bar confirmed) ------------------------------------

def test_badge_inflection_up_is_turn_up():
    # Weak, then crossed up; last 3 bars solidly positive.
    scores = [-3.0, -2.0, -1.0, 0.0, 1.0, 2.0, 3.0]
    assert M.badge(scores, 3) == M.TURN_UP


def test_badge_confirmed_down_is_turn_down():
    scores = [3.0, 2.0, 1.0, 0.0, -1.0, -2.0, -3.0]
    assert M.badge(scores, 3) == M.TURN_DOWN


def test_badge_one_bar_blip_is_flat():
    # A single positive poke that falls back is not a confirmed turn.
    scores = [-3.0, -2.0, 1.0, -1.0, -2.0]
    assert M.badge(scores, 3) == M.FLAT


def test_badge_whole_window_positive_is_strong_not_turn_up():
    scores = [1.0, 2.0, 3.0, 4.0, 5.0]
    assert M.badge(scores, 3) == M.STRONG


def test_badge_whole_window_negative_is_weak():
    scores = [-1.0, -2.0, -3.0, -4.0, -5.0]
    assert M.badge(scores, 3) == M.WEAK


def test_badge_n_changes_threshold():
    # Two positive bars aren't enough at n=3 (flat), but enough at n=2.
    scores = [-2.0, -1.0, 1.0, 2.0]
    assert M.badge(scores, 3) == M.FLAT
    assert M.badge(scores, 2) == M.TURN_UP


def test_badge_too_few_bars_is_flat():
    assert M.badge([1.0, 2.0], 3) == M.FLAT
    assert M.badge([], 3) == M.FLAT


def test_badge_oscillating_is_flat():
    scores = [1.0, -1.0, 1.0, -1.0, 1.0]
    assert M.badge(scores, 3) == M.FLAT


# --- render_vote_strip (drill-in factor strips) -----------------------------

def test_vote_strip_colors_by_sign():
    rendered = M.render_vote_strip([1, -1, 0], width=3)
    plain = _plain(rendered)
    assert len(plain) == 3
    assert M.UP_COLOR in rendered and M.DOWN_COLOR in rendered and "[dim]" in rendered


def test_vote_strip_empty():
    assert M.render_vote_strip([], width=5) == ""


def test_stage_counts_bullish_factors():
    votes = {"pos": [-1, 1], "cross": [1, 1], "a20": [-1, 1], "a60": [-1, -1]}
    # latest bar: pos +1, cross +1, a20 +1, a60 -1 -> 3 of 4 bullish
    assert M.stage(votes) == (3, 4)


# --- ema (display-only smoothing) -------------------------------------------

def test_ema_period_one_returns_input_unchanged():
    scores = [1.0, -2.0, 3.0, -4.0]
    assert M.ema(scores, 1) == scores


def test_ema_empty_returns_empty():
    assert M.ema([], 5) == []


def test_ema_smooths_alternating_signs():
    # Raw alternates sign every bar; a period-5 EMA damps the swings so the
    # smoothed series does not flip sign on every step.
    raw = [5.0, -5.0, 5.0, -5.0, 5.0, -5.0]
    smoothed = M.ema(raw, 5)
    flips = sum(
        1 for a, b in zip(smoothed, smoothed[1:]) if (a > 0) != (b > 0)
    )
    raw_flips = sum(1 for a, b in zip(raw, raw[1:]) if (a > 0) != (b > 0))
    assert flips < raw_flips


def test_ema_carries_nan_as_running_average():
    # A NaN in the middle must not poison the output length or emit NaN.
    out = M.ema([2.0, float("nan"), 2.0], 3)
    assert len(out) == 3
    assert all(v == v for v in out)  # no NaN


# --- run_length + format_run ------------------------------------------------

def test_run_length_counts_trailing_same_sign():
    assert M.run_length([-1.0, -2.0, 3.0, 4.0, 5.0]) == 3


def test_run_length_breaks_on_neutral():
    # A zero bar breaks the run even though the sign before it matches.
    assert M.run_length([3.0, 0.0, 4.0, 5.0]) == 2


def test_run_length_empty_is_zero():
    assert M.run_length([]) == 0


def test_run_length_full_series_exceeds_window():
    # Measured over the whole series, not a trailing window.
    assert M.run_length([2.0] * 50) == 50


def test_format_run_plain_and_capped():
    assert M.format_run(4, cap=99) == "×4"
    assert M.format_run(99, cap=99) == "×99"
    assert M.format_run(100, cap=99) == "×99+"


def test_direction_arrow_by_sign():
    assert _plain(M.direction_arrow(1.5)) == M.ARROW_UP
    assert _plain(M.direction_arrow(-1.5)) == M.ARROW_DOWN
    assert _plain(M.direction_arrow(0.0)) == M.ARROW_FLAT
    assert _plain(M.direction_arrow(None)) == M.ARROW_FLAT


def test_direction_arrow_colors():
    assert M.UP_COLOR in M.direction_arrow(2.0)
    assert M.DOWN_COLOR in M.direction_arrow(-2.0)
    assert "dim" in M.direction_arrow(0.0)
