"""Built-in job: consecutive close-at/below-MA detector with a hit range.

Targets either a single ``code`` or a *universe* (a ``group_id`` / ``scope_type``
/ explicit ``codes`` list) via the shared universe resolver. For a single code it
emits today's flat single-instrument payload; for a universe it fans out over the
members and emits one aggregated payload listing every member whose below-MA
streak falls within ``[lo, hi]``. The streak is the number of most-recent
consecutive bars whose close sits at/below the SMA, computed directly from the
kline series on every run -- it does not depend on prior runs, so missed or extra
runs cannot skew it.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
from core_data import Frequency

from app.services.indicators import get_engine, indicator_column
from app.services.scheduler.context import JobContext
from app.services.scheduler.registry import HitField, ParamField, job_registry
from app.services.scheduler.universe import (
    UniverseMember,
    resolve_universe,
    run_per_instrument,
)

_MIN_BARS_PAD = 2


async def _scan_streak(
    ctx: JobContext, code: str, freq: str, period: int
) -> tuple[int, float, float] | None:
    """Compute the trailing below-SMA streak for one code.

    Returns ``(streak, close, ma)`` from the latest bar, or ``None`` when there
    are not enough bars to evaluate.
    """
    df = await ctx.kline.fetch(code, freq, bars=period + 60)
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
        if pd.isna(ma_value) or float(close_value) > float(ma_value):
            break
        streak += 1
    return streak, round(float(close_series.iloc[-1]), 4), round(float(ma_series.iloc[-1]), 4)


def _hit(
    member: UniverseMember,
    freq: str,
    period: int,
    streak: int,
    close: float,
    ma: float,
) -> dict[str, Any]:
    # ``type`` and ``name`` let a consumer route and label the instrument (a
    # futures chart needs its own market) without looking it up again -- and they
    # still work once the instrument itself has been deleted, which is why the
    # payload self-describes.
    return {
        "code": member.code,
        "type": member.type,
        "name": member.name,
        "frequency": freq,
        "ma_period": period,
        "streak": streak,
        "close": close,
        "ma": ma,
    }


@job_registry.job(
    name="below_ma_streak",
    description="当标的(单个或某分组)连续 [lo, hi] 根 bar 收在 SMA 均线上/下方时告警。",
    requires_code=False,
    supports_group=True,
    params=(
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
            help="连续收于均线下方的根数落在该闭区间时才告警。",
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
            type="string",
            help="监控某一类标的（如 cn_stock）；留空表示不按类型过滤。",
        ),
    ),
    hit_fields=(
        # A run of bars means nothing without knowing how long a bar is, and the
        # MA period belongs to the MA it describes rather than to a column of its
        # own -- a bare 周期 column would read as a finding.
        HitField(key="streak", label="连续", template="{streak} 根{frequency}"),
        HitField(key="close", label="收盘"),
        HitField(key="ma", label="均线", template="MA{ma_period} {ma}"),
    ),
)
async def below_ma_streak(
    ctx: JobContext,
    _state: dict[str, Any] | None,
    *,
    code: str | None = None,
    frequency: str,
    ma_period: int = 20,
    hit_range: list[int] | tuple[int, int] = (2, 10),
    group_id: int | None = None,
    scope_type: str | None = None,
    codes: list[Any] | None = None,
    **_: Any,
) -> dict[str, Any]:
    # --- runtime self-validation (no declarative schema) ---
    freq = Frequency(frequency).value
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
            "below_ma_streak takes either a `code` or a group/scope/codes target, not both"
        )
    if not has_single and not has_universe:
        raise ValueError("below_ma_streak requires a `code` or a group/scope/codes target")

    # --- single-code path (backward compatible flat payload) ---
    if has_single:
        # Resolved rather than assumed: this is the same lookup the universe path
        # uses, and it yields empty type/name for an uncatalogued code instead of
        # failing.
        (member,) = await resolve_universe(ctx, code=str(code))
        scan = await _scan_streak(ctx, member.code, freq, period)
        if scan is None:
            return {"state": {"streak": 0}, "payload": None}
        streak, close, ma = scan
        payload = (
            _hit(member, freq, period, streak, close, ma) if lo <= streak <= hi else None
        )
        return {"state": {"streak": streak}, "payload": payload}

    # --- universe path (aggregated payload over the group's members) ---
    universe = await resolve_universe(
        ctx, scope_type=scope_type, group_id=group_id, codes=codes
    )

    async def _per_code(member: UniverseMember) -> dict[str, Any] | None:
        scan = await _scan_streak(ctx, member.code, freq, period)
        if scan is None:
            return None
        streak, close, ma = scan
        if not (lo <= streak <= hi):
            return None
        return _hit(member, freq, period, streak, close, ma)

    payload = await run_per_instrument(universe, _per_code)
    matched = payload["matched_count"] if payload else 0
    return {
        "state": {"scanned": len(universe), "matched_count": matched},
        "payload": payload,
    }
