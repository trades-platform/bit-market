"""Built-in job: Bollinger band touch alert with an operator-selected band.

Alerts when an instrument's price reaches its Bollinger upper band, lower band,
or either one -- the ``band`` param decides which. The touch is expressed in **%B**
(``(price - lower) / (upper - lower)``), the same measure the ``boll_percent_b``
screener and the TUI use, so one symmetric ``tolerance`` covers both edges and no
third definition of "at the band" enters the codebase.

Targets either a single ``code`` or a *universe* (``group_id`` / ``scope_type`` /
explicit ``codes``) via the shared universe resolver: a single code emits a flat
payload, a universe emits one aggregated payload listing every member that
reached its band.

The job is **stateless**. Both the touch and, under ``repeat="new_touch"``,
whether it is a *new* touch are recomputed from the fetched kline series on every
run -- the preceding bar is evaluated against its own band values rather than
consulting what an earlier run stored. A missed, duplicated or manually triggered
run therefore cannot skew the result.

The last bar of the series is evaluated exactly as fetched, complete or not (as
``ma_streak`` and the screeners do). Waiting for a closed bar is a
scheduling concern, not a job param: a ``windowed`` trigger's signed ``offset``
already shifts every fire point, so a positive offset lands after the bar closes
and a negative one lands before it.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
from core_data import Frequency
from core_ti.schema import resolve_output_names

from app.services.indicators import get_engine
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs.choices import SCOPE_TYPE_OPTIONS
from app.services.scheduler.registry import HitField, ParamField, ParamOption, job_registry
from app.services.scheduler.universe import (
    UniverseMember,
    resolve_universe,
    run_per_instrument,
)

#: Selectable bands, as an operator picks them. ``any`` matches whichever edge
#: the bar reached.
_BAND_OPTIONS = (
    ParamOption(value="upper", label="上轨"),
    ParamOption(value="lower", label="下轨"),
    ParamOption(value="any", label="任一轨"),
)
#: Which of the bar's prices is compared to the band.
_PRICE_REF_OPTIONS = (
    ParamOption(value="close", label="收盘价"),
    ParamOption(value="extreme", label="最高/最低价"),
)
#: Whether a held band keeps alerting.
_REPEAT_OPTIONS = (
    ParamOption(value="new_touch", label="仅首次触碰"),
    ParamOption(value="every", label="每次运行"),
)

_BANDS = tuple(o.value for o in _BAND_OPTIONS)
_PRICE_REFS = tuple(o.value for o in _PRICE_REF_OPTIONS)
_REPEATS = tuple(o.value for o in _REPEAT_OPTIONS)

#: Bars fetched beyond the band period, so the band is warm well before the
#: evaluated tail (mirrors ``ma_streak``).
_BARS_PAD = 60
#: Bars required beyond the band period. ``period + 1`` is the strict minimum for
#: a defined band on both the latest and the preceding bar; one extra keeps the
#: threshold identical to ``ma_streak``'s.
_MIN_BARS_PAD = 2
#: Above this the upper and lower conditions would overlap and "touch" would stop
#: meaning anything (see the change's design doc).
_MAX_TOLERANCE = 0.5


def _bands(
    frame: pd.DataFrame, period: int, std: float
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Compute Bollinger bands on *frame* and return ``(upper, mid, lower)``.

    Column names come from the engine's own output schema rather than a
    hardcoded ``bb_20_upper``, so a change to the engine's naming cannot silently
    break this job.
    """
    engine = get_engine()
    engine.bb(frame, period=period, std=std)
    upper_col, mid_col, lower_col = resolve_output_names(
        engine.get_indicator("bb").outputs, {"period": period, "std": std}
    )
    return frame[upper_col], frame[mid_col], frame[lower_col]


def _percent_b(price: float, upper: Any, lower: Any) -> float | None:
    """Unclamped %B, or ``None`` when the band cannot support one.

    ``None`` means a warm-up bar (NaN band) or a collapsed band
    (``upper == lower``, e.g. a halted or limit-locked window) that would divide
    by zero. A price that pierces a band is *not* clamped -- %B past 1 or below 0
    is exactly the extreme worth alerting on.
    """
    if pd.isna(upper) or pd.isna(lower):
        return None
    width = float(upper) - float(lower)
    if width == 0:
        return None
    return (price - float(lower)) / width


def _reaches(pct_b: float, band: str, tolerance: float) -> bool:
    """Whether *pct_b* reaches *band*, which must be ``upper`` or ``lower``.

    The upper band is reached at ``%B >= 1 - tolerance`` and the lower at
    ``%B <= tolerance``, so one tolerance means the same distance from whichever
    edge is asked about. ``any`` is resolved by the caller, which has to evaluate
    each edge against its own price.
    """
    if band == "upper":
        return pct_b >= 1.0 - tolerance
    return pct_b <= tolerance


def _price_at(
    frame: pd.DataFrame, index: int, band: str, price_ref: str
) -> float | None:
    """The price of bar *index* to compare against *band*.

    ``close`` compares the closing price (did it *close* outside the band).
    ``extreme`` compares the bar's high to the upper band and its low to the
    lower band (did it *reach* the band at all). A missing column or an absent
    value yields ``None``, which routes the instrument to the skip path.
    """
    column = "close" if price_ref == "close" else ("high" if band == "upper" else "low")
    if column not in frame.columns:
        return None
    value = frame[column].iloc[index]
    return None if pd.isna(value) else float(value)


#: One bar's verdict: ``(matched band, compared price, %B)``.
_BarTouch = tuple[str, float, float]


def _evaluate_bar(
    frame: pd.DataFrame,
    index: int,
    upper: pd.Series,
    lower: pd.Series,
    band: str,
    price_ref: str,
    tolerance: float,
) -> _BarTouch | None:
    """Whether bar *index* reaches a band, and which one.

    ``band="any"`` evaluates both edges, which matters under
    ``price_ref="extreme"``: the high is tested against the upper band and the
    low against the lower band, so the two candidates carry *different* prices
    and a single wide bar can reach both.
    """
    band_high, band_low = upper.iloc[index], lower.iloc[index]
    candidates = ("upper", "lower") if band == "any" else (band,)

    matches: dict[str, _BarTouch] = {}
    for candidate in candidates:
        price = _price_at(frame, index, candidate, price_ref)
        if price is None:
            continue
        pct_b = _percent_b(price, band_high, band_low)
        if pct_b is None or not _reaches(pct_b, candidate, tolerance):
            continue
        matches[candidate] = (candidate, price, pct_b)

    if not matches:
        return None
    # Reaching the upper band implies %B >= 1 - tolerance, and tolerance is
    # capped at _MAX_TOLERANCE (0.5), so an upper hit always sits at or above the
    # mid -- it is by construction the nearer edge whenever both matched. Raising
    # that cap would make this a genuine choice again.
    return matches.get("upper") or matches["lower"]


def _hit(
    member: UniverseMember,
    freq: str,
    period: int,
    std: float,
    touch: _BarTouch,
    upper: float,
    mid: float,
    lower: float,
) -> dict[str, Any]:
    """One matched instrument, carrying enough context to act on without a lookup.

    ``type`` and ``name`` are part of that: routing the instrument (a futures
    chart needs its own market) and naming it must not require a second lookup,
    which would also fail once the instrument itself has been deleted.
    """
    band, price, pct_b = touch
    return {
        "code": member.code,
        "type": member.type,
        "name": member.name,
        "frequency": freq,
        "band": band,
        "period": period,
        "std": std,
        "price": round(price, 4),
        "percent_b": round(pct_b, 4),
        "upper": round(float(upper), 4),
        "mid": round(float(mid), 4),
        "lower": round(float(lower), 4),
    }


async def _scan_touch(
    ctx: JobContext,
    member: UniverseMember,
    freq: str,
    *,
    band: str,
    period: int,
    std: float,
    tolerance: float,
    price_ref: str,
    repeat: str,
) -> dict[str, Any] | None:
    """Evaluate one code, returning its hit dict or ``None``.

    ``None`` covers both "did not reach the band" and "could not be evaluated"
    (no data, too little history, collapsed band): a member that cannot be judged
    is skipped rather than reported or raised, so one bad instrument never aborts
    a universe scan.
    """
    df = await ctx.kline.fetch(
        member.code, freq, bars=period + _BARS_PAD, market=member.market
    )
    if df is None or len(df) < period + _MIN_BARS_PAD:
        return None

    frame = df.copy()
    upper, mid, lower = _bands(frame, period, std)

    latest = _evaluate_bar(frame, -1, upper, lower, band, price_ref, tolerance)
    if latest is None:
        return None

    if repeat == "new_touch":
        previous = _evaluate_bar(frame, -2, upper, lower, band, price_ref, tolerance)
        # Only the *same* edge suppresses the alert, so a flip from the lower
        # band to the upper one still reads as a new touch.
        if previous is not None and previous[0] == latest[0]:
            return None

    return _hit(
        member,
        freq,
        period,
        std,
        latest,
        upper.iloc[-1],
        mid.iloc[-1],
        lower.iloc[-1],
    )


def _choice(name: str, value: Any, allowed: tuple[str, ...]) -> str:
    """Validate an enum param, naming the offending field in the error."""
    text = str(value)
    if text not in allowed:
        raise ValueError(f"`{name}` must be one of {'/'.join(allowed)} (got '{text}')")
    return text


def validate(
    *,
    code: str | None = None,
    frequency: str,
    band: str = "upper",
    period: int = 20,
    std: float = 2.0,
    tolerance: float = 0.0,
    price_ref: str = "close",
    repeat: str = "every",
    group_id: int | None = None,
    scope_type: str | None = None,
    codes: list[Any] | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Check and normalise this job's parameters, raising on anything invalid.

    Called twice per configured job: once when the row is saved, so a mistake is
    refused where it is made rather than a trigger cycle later, and once when the
    job runs, because a row can be edited straight into the database and must not
    be trusted to have come through the save path.

    It returns the normalised values rather than only raising -- the checks and
    the conversions are one pass, and having the job redo ``int(period)`` and the
    enum coercions afterwards would be two passes that can disagree.
    """
    freq = Frequency(frequency).value
    band = _choice("band", band, _BANDS)
    price_ref = _choice("price_ref", price_ref, _PRICE_REFS)
    repeat = _choice("repeat", repeat, _REPEATS)

    period_i = int(period)
    if period_i < 2:
        raise ValueError("`period` must be >= 2")
    std_f = float(std)
    if std_f <= 0:
        raise ValueError("`std` must be > 0")
    tolerance_f = float(tolerance)
    if not 0.0 <= tolerance_f <= _MAX_TOLERANCE:
        raise ValueError(f"`tolerance` must be within [0, {_MAX_TOLERANCE}]")

    has_single = bool(code)
    has_universe = group_id is not None or scope_type is not None or bool(codes)
    if has_single and has_universe:
        raise ValueError(
            "boll_band_touch takes either a `code` or a group/scope/codes target, not both"
        )
    if not has_single and not has_universe:
        raise ValueError("boll_band_touch requires a `code` or a group/scope/codes target")

    return {
        "freq": freq,
        "has_single": has_single,
        "scan_kwargs": {
            "band": band,
            "period": period_i,
            "std": std_f,
            "tolerance": tolerance_f,
            "price_ref": price_ref,
            "repeat": repeat,
        },
    }


@job_registry.job(
    name="boll_band_touch",
    # 触碰, not 突破: reaching the band is the event, and price may sit there
    # without breaking out.
    label="布林轨触碰",
    description=(
        "当标的(单个或某分组)价格触及布林带上轨/下轨(或任一轨)时告警。"
        "触碰以 %B 衡量,容差对两条轨对称。默认每次运行只要触碰就告警;"
        "贴轨行情会持续告警,改用 repeat=new_touch 只在首次触碰时提醒。"
        "最新一根 bar 按取回的原样评估,不判断是否走完——要等收线请用 windowed 触发器的正 offset。"
    ),
    requires_code=False,
    supports_group=True,
    params=(
        ParamField(
            name="band",
            label="监控轨道",
            type="enum",
            default="upper",
            options=_BAND_OPTIONS,
            help="upper=上轨(突破/超买),lower=下轨(超卖/支撑),any=任一轨触及即告警。",
        ),
        ParamField(
            name="period",
            label="布林带周期",
            type="int",
            default=20,
            help="中轨移动平均的周期(>=2)。",
        ),
        ParamField(
            name="std",
            label="标准差倍数",
            type="float",
            default=2.0,
            help="上下轨相对中轨的标准差倍数(>0),常用 2.0。",
        ),
        ParamField(
            name="tolerance",
            label="触碰容差 (%B)",
            type="float",
            default=0.0,
            help=(
                "距离所选轨道多近算触碰,取值 0~0.5。0 表示价格触及或穿越轨道;"
                "0.05 表示上轨 %B>=0.95、下轨 %B<=0.05。超过 0.5 上下轨条件会重叠,故不允许。"
            ),
        ),
        ParamField(
            name="price_ref",
            label="比较价格",
            type="enum",
            default="close",
            options=_PRICE_REF_OPTIONS,
            help="close=用收盘价(是否收在轨外);extreme=上轨比最高价、下轨比最低价(是否摸到过)。",
        ),
        ParamField(
            name="repeat",
            label="重复告警",
            type="enum",
            default="every",
            options=_REPEAT_OPTIONS,
            help="every=每次运行只要触碰就告警(默认)；new_touch=仅在上一根未触碰时告警，可抑制贴轨行情的刷屏。",
        ),
        ParamField(
            name="group_id",
            label="分组 ID",
            type="int",
            help="监控某个自选分组的全部成员;与单个代码二选一。",
        ),
        ParamField(
            name="scope_type",
            label="标的类型",
            type="enum",
            options=SCOPE_TYPE_OPTIONS,
            help="监控某一类标的;留空表示不按类型过滤。",
        ),
    ),
    hit_fields=(
        # The timeframe rides with the band: "上轨" alone does not say whether it
        # was reached on a 5-minute bar or a daily one, which is the difference
        # between noise and a signal.
        HitField(key="band", label="轨道", template="{frequency} {band}"),
        HitField(key="percent_b", label="%B"),
        HitField(key="price", label="价格"),
        HitField(key="lower", label="下轨"),
        HitField(key="mid", label="中轨"),
        HitField(key="upper", label="上轨"),
    ),
    name_template="布林{band}触碰",
    validate_params=validate,
)
async def boll_band_touch(
    ctx: JobContext,
    _state: dict[str, Any] | None,
    *,
    code: str | None = None,
    frequency: str,
    band: str = "upper",
    period: int = 20,
    std: float = 2.0,
    tolerance: float = 0.0,
    price_ref: str = "close",
    repeat: str = "every",
    group_id: int | None = None,
    scope_type: str | None = None,
    codes: list[Any] | None = None,
    **_: Any,
) -> dict[str, Any]:
    checked = validate(
        code=code,
        frequency=frequency,
        band=band,
        period=period,
        std=std,
        tolerance=tolerance,
        price_ref=price_ref,
        repeat=repeat,
        group_id=group_id,
        scope_type=scope_type,
        codes=codes,
    )
    freq = checked["freq"]
    scan_kwargs = checked["scan_kwargs"]

    # --- single-code path (flat payload, mirroring ma_streak) ---
    if checked["has_single"]:
        # Resolved rather than assumed: the same lookup the universe path uses,
        # yielding empty type/name for an uncatalogued code instead of failing.
        (member,) = await resolve_universe(ctx.db, code=str(code))
        hit = await _scan_touch(ctx, member, freq, **scan_kwargs)
        return {"state": {"matched": hit is not None}, "payload": hit}

    # --- universe path (aggregated payload over the members) ---
    universe = await resolve_universe(
        ctx.db, scope_type=scope_type, group_id=group_id, codes=codes
    )

    async def _per_code(member: UniverseMember) -> dict[str, Any] | None:
        return await _scan_touch(ctx, member, freq, **scan_kwargs)

    payload = await run_per_instrument(universe, _per_code)
    matched = payload["matched_count"] if payload else 0
    return {
        "state": {"scanned": len(universe), "matched_count": matched},
        "payload": payload,
    }
