"""MA20/MA60 trend-continuation pullback signal.

A pure, IO-free detector that reads the latest closed bar of one OHLC frame and
decides whether a *trend-continuation pullback* setup is present:

* **Sell** — death cross (MA20 < MA60) with price bouncing back **up** to touch
  **MA20** — the bar's **high** reaching within ``touch_tol`` % of the MA, its
  close within ``band`` %, distance closing toward the MA. A bounce to a falling
  MA is a resistance test — a good short. The MA20 touch needs *both* MAs sloping
  down (angle < 0) with at least one steeply down (angle ≤ ``-theta``). A **MA60**
  sell is **not** emitted: it backtests as a negative-expectancy fade, so the
  short side is MA20-only.
* **Buy** — golden cross (MA20 > MA60), price pulls back **down** so the bar's
  **low** reaches within ``touch_tol`` % of MA20 or MA60. A **MA20** touch needs
  both angles > 0 with at least one steeply up (angle ≥ ``+theta``); a **MA60**
  touch only requires MA60 itself to slope up by at least ``ma60_min_angle``
  degrees (tuned separately from ``theta``), regardless of MA20's direction or
  how steep MA20 is.

The trend gates (cross + angle checks) act as a regime filter that auto-selects
the side that pays; a backtest over 18 ETFs confirmed the cost-adjusted edge and
that a Bollinger-band touch adds nothing under these gates, so it is deliberately
excluded here.

Distance to a moving average is the signed percentage deviation
``(close − MA) / MA × 100``. "Closing toward the MA" is judged from the last two
bars' distance, and a *touch* additionally requires the latest bar's approaching
wick to have come within ``touch_tol`` % of the MA — the **low** for a pullback
down to a rising MA (buy) and the **high** for a bounce up to a falling MA
(sell). The wick need not pierce the MA; it only has to reach within
``touch_tol`` of it. Closing merely within ``band`` of a MA the price's wick
never approached does not count. The function needs ``MA_LONG + 1`` bars to warm
MA60; with fewer it returns a result flagged ``insufficient_history`` and no
signal rather than emitting a partial reading.

This module imports nothing from the scheduler, database, or UI; it is exercised
with hand-built DataFrames.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from app.services.analysis.scoring import MA_LONG, MA_SHORT
from app.services.indicators import get_engine, indicator_column

#: Default proximity band (percent) and angle threshold (degrees). Backtest-tuned
#: defaults — ``band`` 0.3 starved the signal, 0.7 kept the edge.
DEFAULT_BAND = 0.7
DEFAULT_THETA = 8.0
#: Default touch tolerance (percent): how close the approaching wick (low for a
#: buy, high for a sell) must get to the MA to count as a genuine touch. Tighter
#: than ``band`` on purpose — ``band`` is the outer close-proximity gate, this is
#: the wick-precision gate that keeps price floating a few ticks off a steep MA
#: from registering a spurious touch.
DEFAULT_TOUCH_TOL = 0.15
#: Minimum ``angle60`` (degrees) a **MA60** buy touch requires. Separate from
#: ``theta`` (the MA20 gate) so the long-MA pullback can be tuned on its own; a
#: small positive floor filters out near-flat MA60 grazes that backtest as
#: noise. Basket-tuned default 3° lifted the MA60 buy win rate without gutting
#: the signal count.
DEFAULT_MA60_MIN_ANGLE = 3.0


@dataclass(frozen=True)
class MaConfluence:
    """Latest-bar MA-confluence signal snapshot for one instrument/timeframe.

    ``side`` is ``"buy"``, ``"sell"`` or ``None`` (no setup). ``touched`` names
    the MA line price is hugging (``"ma20"``/``"ma60"``) when a side fired, else
    ``None``. When ``insufficient_history`` is ``True`` the frame was too short to
    warm MA60 and ``side`` is always ``None``.
    """

    as_of: pd.Timestamp
    close: float
    side: str | None
    touched: str | None
    ma20: float | None
    ma60: float | None
    angle20: float | None
    angle60: float | None
    dist20: float | None
    dist60: float | None
    band: float
    theta: float
    touch_tol: float = DEFAULT_TOUCH_TOL
    ma60_min_angle: float = DEFAULT_MA60_MIN_ANGLE
    insufficient_history: bool = False


def _dist(close: float, ma: float) -> float:
    """Signed percentage deviation of close from MA ``(close − MA) / MA × 100``."""
    return (close - ma) / ma * 100.0


def compute_ma_confluence(
    frame: pd.DataFrame | None,
    *,
    band: float = DEFAULT_BAND,
    theta: float = DEFAULT_THETA,
    touch_tol: float = DEFAULT_TOUCH_TOL,
    ma60_min_angle: float = DEFAULT_MA60_MIN_ANGLE,
) -> MaConfluence | None:
    """Detect a MA20/MA60 trend-continuation pullback on the latest closed bar.

    ``frame`` needs ``close`` plus ``high``/``low`` (for the ATR-normalised MA
    angle). Returns ``None`` only when the frame is missing/degenerate; a frame
    that is present but too short for MA60 returns a snapshot with
    ``insufficient_history=True`` and ``side=None``. Never touches Bollinger
    bands — the trigger set is limited to proximity to MA20/MA60 under the trend
    gates.
    """
    if frame is None or "close" not in frame.columns or len(frame) < 2:
        return None

    f = frame.copy()
    close_last = float(f["close"].iloc[-1])
    as_of = f.index[-1]

    if len(f) < MA_LONG + 1:
        return MaConfluence(
            as_of=as_of,
            close=close_last,
            side=None,
            touched=None,
            ma20=None,
            ma60=None,
            angle20=None,
            angle60=None,
            dist20=None,
            dist60=None,
            band=band,
            theta=theta,
            touch_tol=touch_tol,
            ma60_min_angle=ma60_min_angle,
            insufficient_history=True,
        )

    engine = get_engine()
    engine.sma(f, period=MA_SHORT)
    engine.sma(f, period=MA_LONG)
    engine.ma_angle(f, ma_period=MA_SHORT)
    engine.ma_angle(f, ma_period=MA_LONG)

    ma20_col = f[indicator_column("sma", period=MA_SHORT)]
    ma60_col = f[indicator_column("sma", period=MA_LONG)]
    a20_col = f[indicator_column("ma_angle", ma_period=MA_SHORT)]
    a60_col = f[indicator_column("ma_angle", ma_period=MA_LONG)]

    ma20 = ma20_col.iloc[-1]
    ma60 = ma60_col.iloc[-1]
    angle20 = a20_col.iloc[-1]
    angle60 = a60_col.iloc[-1]
    close_prev = float(f["close"].iloc[-2])
    ma20_prev = ma20_col.iloc[-2]
    ma60_prev = ma60_col.iloc[-2]

    warmed = all(
        pd.notna(v)
        for v in (ma20, ma60, angle20, angle60, ma20_prev, ma60_prev)
    )
    if not warmed:
        return MaConfluence(
            as_of=as_of,
            close=close_last,
            side=None,
            touched=None,
            ma20=float(ma20) if pd.notna(ma20) else None,
            ma60=float(ma60) if pd.notna(ma60) else None,
            angle20=float(angle20) if pd.notna(angle20) else None,
            angle60=float(angle60) if pd.notna(angle60) else None,
            dist20=None,
            dist60=None,
            band=band,
            theta=theta,
            touch_tol=touch_tol,
            ma60_min_angle=ma60_min_angle,
            insufficient_history=True,
        )

    ma20 = float(ma20)
    ma60 = float(ma60)
    angle20 = float(angle20)
    angle60 = float(angle60)
    dist20 = _dist(close_last, ma20)
    dist60 = _dist(close_last, ma60)
    dist20_prev = _dist(close_prev, float(ma20_prev))
    dist60_prev = _dist(close_prev, float(ma60_prev))

    near20 = abs(dist20) <= band
    near60 = abs(dist60) <= band
    # A genuine "touch" needs the latest bar's *approaching wick* to have come
    # within ``touch_tol`` % of the MA — the low for a pullback down to a rising
    # MA (buy), the high for a bounce up to a falling MA (sell). The wick need
    # not pierce the MA, only reach within tolerance of it. This keeps a
    # low-volatility name riding a few ticks off a steep MA from firing on every
    # minor tick (its close sits inside ``band`` but the wick never nears the
    # line). Fall back to close-proximity only when a bar range is unavailable.
    if "high" in f.columns and "low" in f.columns:
        high_last = float(f["high"].iloc[-1])
        low_last = float(f["low"].iloc[-1])
        tol = touch_tol / 100.0
        # Low reached down to within tol of (or below) the MA → buy-side touch.
        reach_dn20 = low_last <= ma20 * (1.0 + tol)
        reach_dn60 = low_last <= ma60 * (1.0 + tol)
        # High reached up to within tol of (or above) MA20 → sell-side touch
        # (MA60 sells are not emitted, so only the MA20 high wick is needed).
        reach_up20 = high_last >= ma20 * (1.0 - tol)
    else:
        reach_dn20 = reach_up20 = near20
        reach_dn60 = near60
    # "Rising" = distance increasing toward a MA above the price (bounce up);
    # "falling" = distance decreasing toward a MA below the price (pullback down).
    up20 = near20 and reach_up20 and dist20 > dist20_prev
    dn20 = near20 and reach_dn20 and dist20 < dist20_prev
    dn60 = near60 and reach_dn60 and dist60 < dist60_prev

    side: str | None = None
    touched: str | None = None
    # MA20-touch setups keep the strict gate: a pullback/bounce to the *short* MA
    # is a continuation signal only when **both** MAs slope the trend way, with
    # at least one steep. The **MA60** touch is buy-only (a MA60 *sell* backtests
    # as a negative-expectancy fade and is deliberately not emitted): a pullback
    # to the *long* MA drops the MA20-direction requirement and only asks that
    # MA60 itself slopes up by at least ``ma60_min_angle`` degrees — MA20 may
    # already point down (a deeper flush after the short MA rolled over).
    sell_ma20 = (
        up20
        and ma20 < ma60
        and angle20 < 0
        and angle60 < 0
        and (angle20 <= -theta or angle60 <= -theta)
    )
    buy_ma20 = (
        dn20
        and ma20 > ma60
        and angle20 > 0
        and angle60 > 0
        and (angle20 >= theta or angle60 >= theta)
    )
    buy_ma60 = dn60 and ma20 > ma60 and angle60 > 0 and angle60 >= ma60_min_angle
    if sell_ma20:
        side = "sell"
        touched = "ma20"
    elif buy_ma20 or buy_ma60:
        side = "buy"
        touched = "ma20" if buy_ma20 else "ma60"

    return MaConfluence(
        as_of=as_of,
        close=close_last,
        side=side,
        touched=touched,
        ma20=ma20,
        ma60=ma60,
        angle20=angle20,
        angle60=angle60,
        dist20=dist20,
        dist60=dist60,
        band=band,
        theta=theta,
        touch_tol=touch_tol,
        ma60_min_angle=ma60_min_angle,
        insufficient_history=False,
    )
