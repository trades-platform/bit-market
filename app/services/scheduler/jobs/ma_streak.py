"""Built-in job: consecutive close-on-one-side-of-MA detector with a hit range.

Targets either a single ``code`` or a *universe* (a ``group_id`` / ``scope_type``
/ explicit ``codes`` list) via the shared universe resolver. For a single code it
emits today's flat single-instrument payload; for a universe it fans out over the
members and emits one aggregated payload listing every member whose streak falls
within ``[lo, hi]``. The streak is the number of most-recent consecutive bars
whose close sits on the watched side of the SMA -- ``side="below"`` (the default,
and the job's original and only behaviour) or ``side="above"``. It is computed
directly from the kline series on every run, so it does not depend on prior runs
and missed or extra runs cannot skew it.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
from core_data import Frequency

from app.services.indicators import get_engine, indicator_column
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs.choices import SCOPE_TYPE_OPTIONS
from app.services.scheduler.registry import HitField, ParamField, ParamOption, job_registry
from app.services.scheduler.universe import (
    UniverseMember,
    resolve_universe,
    run_per_instrument,
)

_MIN_BARS_PAD = 2

#: Which side of the moving average the streak counts, as an operator picks it.
_SIDE_OPTIONS = (
    ParamOption(value="below", label="下方"),
    ParamOption(value="above", label="上方"),
)
_SIDES = tuple(o.value for o in _SIDE_OPTIONS)


def _breaks_streak(close: float, ma: float, side: str) -> bool:
    """Whether this bar ends the run.

    A close exactly *on* the average does not break either side: the comparison
    is strict, so an equal bar counts toward whichever side is being watched.
    That looks like an inconsistency -- the same bar counts for both -- but only
    one side is evaluated per run. It is deliberate rather than incidental:
    ``below`` has always broken on ``close > ma`` rather than ``>=``, and
    tightening it now would silently change the behaviour of every job already
    configured. ``above`` is its exact mirror.
    """
    return close < ma if side == "above" else close > ma


def validate(
    *,
    code: str | None = None,
    frequency: str,
    side: str = "below",
    ma_period: int = 20,
    hit_range: list[int] | tuple[int, int] = (2, 10),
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
    the conversions are one pass, and having the job redo ``int(ma_period)`` and
    the side normalisation afterwards would be two passes that can disagree.
    """
    freq = Frequency(frequency).value
    # `params` is a free-form JSON column, so an unset side arrives as a missing
    # key from the admin form but can be an explicit null from the API or a
    # script. Both mean "unset"; without the falsy check `str(None)` would become
    # the string "none" and be rejected as an unknown side.
    watched = str(side or "below").strip().lower()
    if watched not in _SIDES:
        raise ValueError(f"`side` must be one of {'/'.join(_SIDES)} (got '{side}')")
    period = int(ma_period)
    if period < 1:
        raise ValueError("`ma_period` must be >= 1")
    lo, hi = int(hit_range[0]), int(hit_range[1])
    if lo < 1 or hi < lo:
        raise ValueError("`hit_range` must satisfy 1 <= lo <= hi")

    has_single = bool(code)
    has_universe = group_id is not None or scope_type is not None or bool(codes)
    if has_single and has_universe:
        raise ValueError(
            "ma_streak takes either a `code` or a group/scope/codes target, not both"
        )
    if not has_single and not has_universe:
        raise ValueError("ma_streak requires a `code` or a group/scope/codes target")

    return {
        "freq": freq,
        "side": watched,
        "period": period,
        "lo": lo,
        "hi": hi,
        "has_single": has_single,
    }


async def _scan_streak(
    ctx: JobContext, member: UniverseMember, freq: str, period: int, side: str
) -> tuple[int, float, float] | None:
    """Compute the trailing on-side SMA streak for one code.

    Returns ``(streak, close, ma)`` from the latest bar, or ``None`` when there
    are not enough bars to evaluate.
    """
    df = await ctx.kline.fetch(
        member.code, freq, bars=period + 60, market=member.market
    )
    if df is None or len(df) < period + _MIN_BARS_PAD:
        return None

    frame = df.copy()
    engine = get_engine()
    engine.sma(frame, period=period)
    ma_series = frame[indicator_column("sma", period=period)]
    close_series = frame["close"]

    streak = 0
    for close_value, ma_value in zip(
        reversed(close_series.tolist()), reversed(ma_series.tolist()), strict=False
    ):
        if pd.isna(ma_value) or _breaks_streak(float(close_value), float(ma_value), side):
            break
        streak += 1
    return streak, round(float(close_series.iloc[-1]), 4), round(float(ma_series.iloc[-1]), 4)


def _hit(
    member: UniverseMember,
    freq: str,
    period: int,
    side: str,
    streak: int,
    close: float,
    ma: float,
) -> dict[str, Any]:
    # ``type`` and ``name`` let a consumer route and label the instrument (a
    # futures chart needs its own market) without looking it up again -- and they
    # still work once the instrument itself has been deleted, which is why the
    # payload self-describes. ``side`` is recorded for the same reason: without it
    # "连续 6 根" does not say which side of the average, and a reader would have
    # to open the job definition to find out.
    return {
        "code": member.code,
        "type": member.type,
        "name": member.name,
        "frequency": freq,
        "ma_period": period,
        "side": side,
        "streak": streak,
        "close": close,
        "ma": ma,
    }


@job_registry.job(
    # Registered as `ma_streak`, with the old `ma_streak` deliberately not
    # aliased: `JobRegistry.list_names()` feeds the admin form's job picker, so an
    # alias would keep offering the deprecated name for new rows forever.
    name="ma_streak",
    # Not 上穿/跌破MA: this counts bars that have *closed* on one side of the
    # average -- a state -- and detects no crossing at all. A label is read
    # instead of the description, so an inaccurate one is believed and nothing
    # later contradicts it.
    label="均线上下方连续",
    description="当标的(单个或某分组)连续 [lo, hi] 根 bar 收在 SMA 均线下方/上方时告警。",
    requires_code=False,
    supports_group=True,
    params=(
        ParamField(
            name="side",
            label="方向",
            type="enum",
            default="below",
            options=_SIDE_OPTIONS,
            help="below=连续收在均线下方；above=连续收在均线上方。",
        ),
        ParamField(
            name="ma_period",
            label="均线周期",
            type="int",
            default=20,
            help="收盘价对比的 SMA 周期（>=1）。",
        ),
        ParamField(
            name="hit_range",
            label="连续区间 [lo, hi]",
            type="int_pair",
            default=(2, 10),
            help="连续收于均线同一侧的根数落在该闭区间时才告警。",
        ),
        ParamField(
            name="group_id",
            label="分组 ID",
            type="int",
            help="监控某个自选分组的全部成员；与单个代码二选一。",
        ),
        ParamField(
            name="scope_type",
            label="标的类型",
            type="enum",
            options=SCOPE_TYPE_OPTIONS,
            help="监控某一类标的；留空表示不按类型过滤。",
        ),
    ),
    hit_fields=(
        # `side` is its own field rather than being folded into the streak's
        # template. Composing it in would reference a key that alerts recorded
        # before this parameter existed do not carry, and an incomplete template
        # falls back to the bare value -- so every historical alert would lose its
        # "根5分" and read as a naked number. As its own field it simply does not
        # appear for those alerts, because a column is only rendered when at least
        # one target recorded it.
        #
        # No `{frequency}` here: the streak below already carries it, and naming
        # the timeframe twice on one row reads as two separate findings.
        HitField(key="side", label="方向"),
        # A run of bars means nothing without knowing how long a bar is, and the
        # MA period belongs to the MA it describes rather than to a column of its
        # own -- a bare 周期 column would read as a finding.
        HitField(key="streak", label="连续", template="{streak} 根{frequency}"),
        HitField(key="close", label="收盘"),
        HitField(key="ma", label="均线", template="MA{ma_period} {ma}"),
    ),
    # 上方/下方, not 突破/跌破: this counts closes on one side of the average, and
    # detects no crossing. A name is read instead of the definition.
    name_template="MA{ma_period}{side}连续",
    validate_params=validate,
)
async def ma_streak(
    ctx: JobContext,
    _state: dict[str, Any] | None,
    *,
    code: str | None = None,
    frequency: str,
    side: str = "below",
    ma_period: int = 20,
    hit_range: list[int] | tuple[int, int] = (2, 10),
    group_id: int | None = None,
    scope_type: str | None = None,
    codes: list[Any] | None = None,
    **_: Any,
) -> dict[str, Any]:
    checked = validate(
        code=code,
        frequency=frequency,
        side=side,
        ma_period=ma_period,
        hit_range=hit_range,
        group_id=group_id,
        scope_type=scope_type,
        codes=codes,
    )
    freq = checked["freq"]
    watched = checked["side"]
    period = checked["period"]
    lo, hi = checked["lo"], checked["hi"]

    # --- single-code path (backward compatible flat payload) ---
    if checked["has_single"]:
        # Resolved rather than assumed: this is the same lookup the universe path
        # uses, and it yields empty type/name for an uncatalogued code instead of
        # failing.
        (member,) = await resolve_universe(ctx.db, code=str(code))
        scan = await _scan_streak(ctx, member, freq, period, watched)
        if scan is None:
            return {"state": {"streak": 0}, "payload": None}
        streak, close, ma = scan
        payload = (
            _hit(member, freq, period, watched, streak, close, ma)
            if lo <= streak <= hi
            else None
        )
        return {"state": {"streak": streak}, "payload": payload}

    # --- universe path (aggregated payload over the group's members) ---
    universe = await resolve_universe(
        ctx.db, scope_type=scope_type, group_id=group_id, codes=codes
    )

    async def _per_code(member: UniverseMember) -> dict[str, Any] | None:
        scan = await _scan_streak(ctx, member, freq, period, watched)
        if scan is None:
            return None
        streak, close, ma = scan
        if not (lo <= streak <= hi):
            return None
        return _hit(member, freq, period, watched, streak, close, ma)

    payload = await run_per_instrument(universe, _per_code)
    matched = payload["matched_count"] if payload else 0
    return {
        "state": {"scanned": len(universe), "matched_count": matched},
        "payload": payload,
    }
