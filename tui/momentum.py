"""1min momentum composite, badge, and strip rendering (pure logic).

This module is deliberately Textual-/core_ti-/pandas-free: it works over plain
lists of already-derived factor series, so the composite formula, the turn
detector, and the strip renderer all unit-test headlessly. The app layer is
responsible for turning a close series into the four factor series
(``ma60`` line, ``cross_state``, ``ma20_angle``, ``ma60_angle``) via ``core_ti``
and feeding them in.

The composite blends four MA factors per bar with structural weights (design D2),
ordered slow/clean → fast/noisy so the noisier, less-confirmed factors carry the
least weight:

    MA60 angle ....................... ×2.0  (structure slope — slowest, cleanest)
    MA20/MA60 cross (golden/dead) ..... ×1.5  (金叉/死叉 — confirmed transition)
    MA60 position (close vs SMA60) .... ×1.0  (站上/跌破 — regime side; raw close*)
    MA20 angle ....................... ×0.5  (short momentum — fastest, noisiest)

Each factor votes ±1 (0 while not warmed up), so a fully-aligned bar scores ±5.
The weighting favours the slowest, least-noisy factors (MA60 slope, the 20/60
cross) so the composite's *sign* tracks confirmed structure rather than being
whipped around by one tick; the faster factors add lead/early-warning but can't
unilaterally flip the sign. :func:`factor_votes` exposes the per-factor votes for
the drill-in panel (how many of the four align reads the turn's maturity).

*``pos`` compares the raw, unsmoothed close to SMA60, so it would flip on any poke
across the line; it is dead-banded by ATR (``POS_ATR_BAND``) to suppress that
noise — see :func:`factor_votes`.
"""

from __future__ import annotations

from typing import Sequence

#: Structural weights (design D2). Fixed for v1; not user-configurable.
#: Slowest/cleanest factor (MA60 slope) heaviest; noisiest (MA20 slope) lightest.
WEIGHT_A60 = 2.0
WEIGHT_CROSS = 1.5
WEIGHT_POS = 1.0
WEIGHT_A20 = 0.5

#: ``pos`` dead-band: ignore price within this many ATRs of SMA60 so a single
#: spike across the line doesn't flip the (noisy, unsmoothed-close) regime vote.
#: 0 disables the band. Fixed for v1.
POS_ATR_BAND = 0.15

#: Badge verdicts.
TURN_UP = "转多"
TURN_DOWN = "走弱"
STRONG = "持续强"
WEAK = "持续弱"
FLAT = "震荡"

#: Muted up/down hues (One Dark palette) — softer than ANSI red/green so the
#: dense 1min动量 strip reads clearly without looking garish on a dark theme
#: (e.g. viewing at work). Retune these two constants to taste; promote to a
#: config knob if runtime tuning is ever wanted.
UP_COLOR = "#e06c75"  # muted red — composite > 0 (多/强)
DOWN_COLOR = "#98c379"  # muted green — composite ≤ 0 (空/弱)


def _sign(value: float | None) -> int:
    """+1 / −1 / 0, treating ``None`` and NaN as a neutral 0 (no vote)."""
    if value is None:
        return 0
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0
    if v != v:  # NaN
        return 0
    if v > 0:
        return 1
    if v < 0:
        return -1
    return 0


def _to_float(value: float | None) -> float | None:
    """``float(value)`` or ``None`` for ``None`` / NaN / non-numeric."""
    try:
        v = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def factor_votes(
    close: Sequence[float],
    ma60: Sequence[float],
    cross_state: Sequence[float],
    ma20_angle: Sequence[float],
    ma60_angle: Sequence[float],
    atr: Sequence[float] | None = None,
    pos_band: float = POS_ATR_BAND,
) -> dict[str, list[int]]:
    """Per-bar ±1/0 vote for each of the four factors (aligned by index).

    Returns ``{"pos": [...], "cross": [...], "a20": [...], "a60": [...]}`` over
    the common length of the inputs. ``pos`` is the close-vs-MA60 side; ``cross``
    is the golden(+1)/dead(−1) cross state; ``a20``/``a60`` are the angle signs.
    The drill-in panel uses these to show each factor's recent strip and the turn
    stage (how many of the four are bullish).

    ``pos`` uses the raw (unsmoothed) close, so a single spike can poke it across
    SMA60. When an ``atr`` series is supplied, ``pos`` votes 0 inside a dead-band
    of ``pos_band`` ATRs around SMA60 (``|close − SMA60| ≤ pos_band·ATR``), so the
    regime vote only flips on a decisive break, not on noise. Omitting ``atr`` (or
    ``pos_band`` ≤ 0) keeps the bare-sign behaviour.
    """
    n = min(len(close), len(ma60), len(cross_state), len(ma20_angle), len(ma60_angle))
    pos: list[int] = []
    cross: list[int] = []
    a20: list[int] = []
    a60: list[int] = []
    atr_seq = atr if (atr is not None and pos_band > 0) else None
    for i in range(n):
        c = close[i]
        m = ma60[i]
        side = _sign(c - m) if c is not None and m is not None else 0
        if side != 0 and atr_seq is not None and i < len(atr_seq):
            a = _to_float(atr_seq[i])
            if a is not None and a > 0 and abs(float(c) - float(m)) <= pos_band * a:
                side = 0
        pos.append(side)
        cross.append(_sign(cross_state[i]))
        a20.append(_sign(ma20_angle[i]))
        a60.append(_sign(ma60_angle[i]))
    return {"pos": pos, "cross": cross, "a20": a20, "a60": a60}


def composite_scores(
    close: Sequence[float],
    ma60: Sequence[float],
    cross_state: Sequence[float],
    ma20_angle: Sequence[float],
    ma60_angle: Sequence[float],
    atr: Sequence[float] | None = None,
    pos_band: float = POS_ATR_BAND,
) -> list[float]:
    """Per-bar structural composite in −5..+5 (design D2).

    Each bar: ``2·a60 + 1.5·cross + 1·pos + 0.5·a20`` where each factor is its
    ±1/0 vote (``pos`` dead-banded by ``atr``; see :func:`factor_votes`).
    Not-yet-warmed factors vote 0, so the range narrows during warmup.
    """
    votes = factor_votes(close, ma60, cross_state, ma20_angle, ma60_angle, atr, pos_band)
    scores: list[float] = []
    for i in range(len(votes["pos"])):
        scores.append(
            WEIGHT_POS * votes["pos"][i]
            + WEIGHT_CROSS * votes["cross"][i]
            + WEIGHT_A60 * votes["a60"][i]
            + WEIGHT_A20 * votes["a20"][i]
        )
    return scores


def badge(scores: Sequence[float], n: int) -> str:
    """Classify the recent composite window into one verdict (design D3).

    Asymmetric, N-bar confirmed:

    * ``转多`` — inflection up off weakness: last ``n`` bars all > 0, preceded at
      some point by a ≤0 bar (buy watch).
    * ``走弱`` — confirmed down drift: last ``n`` bars all ≤ 0, preceded by a >0
      bar (sell watch).
    * ``持续强`` / ``持续弱`` — the whole window is one-sided (mature, no fresh
      turn; informational).
    * ``震荡`` — none of the above (oscillates around 0, or too few bars).

    ``scores`` is oldest→newest over the recent window (caller passes the last
    ``strip_bars``). Requires at least ``n`` bars to confirm a turn.
    """
    if n < 1 or not scores:
        return FLAT
    if len(scores) >= n:
        if all(s > 0 for s in scores):
            return STRONG
        if all(s <= 0 for s in scores):
            return WEAK
    if len(scores) >= n and all(s > 0 for s in scores[-n:]):
        # Tail is solidly positive; a turn only if weakness came before it.
        if any(s <= 0 for s in scores[:-n]):
            return TURN_UP
    if len(scores) >= n and all(s <= 0 for s in scores[-n:]):
        if any(s > 0 for s in scores[:-n]):
            return TURN_DOWN
    return FLAT


def stage(votes: dict[str, list[int]]) -> tuple[int, int]:
    """Latest-bar bullish-factor count over four, e.g. ``(2, 4)``.

    Convenience for the drill-in panel's "X of 4 aligned" read.
    """
    if not votes["pos"]:
        return (0, 4)
    last = {k: v[-1] for k, v in votes.items()}
    bullish = sum(1 for v in last.values() if v > 0)
    return (bullish, 4)


def render_vote_strip(votes: Sequence[int], width: int = 30) -> str:
    """Compact Rich-markup strip of ±1/0 factor votes (drill-in panel).

    Each vote is one block: red ▆ (bullish, +1), green ▆ (bearish, −1), or a dim
    ▁ (neutral/0, e.g. not yet warmed). Color flips make a factor's recent turns
    visible at a glance.
    """
    if width < 1:
        return ""
    window = list(votes[-width:])
    if not window:
        return ""
    parts: list[str] = []
    for v in window:
        if v > 0:
            parts.append(f"[{UP_COLOR}]▆[/{UP_COLOR}]")
        elif v < 0:
            parts.append(f"[{DOWN_COLOR}]▆[/{DOWN_COLOR}]")
        else:
            parts.append("[dim]▁[/dim]")
    return "".join(parts)


def ema(scores: Sequence[float], period: int) -> list[float]:
    """Exponential moving average of ``scores`` (display-only smoothing, D2).

    Seeded from the first value; ``period <= 1`` returns the input unchanged so
    a user can opt out of smoothing. ``None``/NaN entries are carried as the
    running average (no vote), keeping the output the same length as the input.
    """
    out: list[float] = []
    if not scores:
        return out
    if period <= 1:
        return [(_to_float(s) or 0.0) for s in scores]
    alpha = 2.0 / (period + 1)
    prev: float | None = None
    for s in scores:
        v = _to_float(s)
        if v is None:
            out.append(prev if prev is not None else 0.0)
            continue
        prev = v if prev is None else prev + alpha * (v - prev)
        out.append(prev)
    return out


def run_length(scores: Sequence[float]) -> int:
    """Count of trailing same-sign bars in ``scores`` (0 for empty/all-neutral).

    The sign of the last non-neutral bar sets the run; ``0``/``None``/NaN bars
    break it. Computed over whatever series the caller passes — the app feeds the
    full buffer so a mature trend isn't clipped to the visible strip window.
    """
    n = 0
    sign = 0
    for s in reversed(list(scores)):
        v = _sign(s)
        if v == 0:
            break
        if sign == 0:
            sign = v
        if v != sign:
            break
        n += 1
    return n


def format_run(n: int, cap: int = 99) -> str:
    """Format a run length as ``×n``, or ``×cap+`` once it exceeds ``cap``."""
    if n > cap:
        return f"×{cap}+"
    return f"×{n}"


ARROW_UP = "▲"
ARROW_DOWN = "▼"
ARROW_FLAT = "▬"


def direction_arrow(score: float | None) -> str:
    """Rich markup for a colored up/down/flat arrow keyed off a composite score.

    Positive → red up-triangle, negative → green down-triangle, zero/None/NaN →
    a dim flat bar. Colors mirror ``UP_COLOR``/``DOWN_COLOR`` used by the strips.
    """
    v = _sign(score)
    if v > 0:
        return f"[{UP_COLOR}]{ARROW_UP}[/{UP_COLOR}]"
    if v < 0:
        return f"[{DOWN_COLOR}]{ARROW_DOWN}[/{DOWN_COLOR}]"
    return f"[dim]{ARROW_FLAT}[/dim]"
