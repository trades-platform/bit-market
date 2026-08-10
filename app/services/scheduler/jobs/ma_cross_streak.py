"""Built-in job: golden / dead cross streak detector with a hit range.

``core-ti``'s ``ma_cross`` writes ``+1`` on every bar where SMA(fast) is at or
above SMA(slow) and ``-1`` where it is below. That is a *state*, not an event:
the bar a cross happens on is the first bar of a new state, so a streak of one
reads as "crossed on this bar" and a streak of twelve as "has held for twelve".
One measurement therefore answers both "did it just cross" and "how long has it
held", which is why the hit condition is a ``[lo, hi]`` range rather than an
event flag -- ``[1, 1]`` is the event, ``[1, 3]`` is "recently", ``[20, 999]`` is
"a while".

Targets either a single ``code`` or a *universe* (``group_id`` / ``scope_type`` /
explicit ``codes``) through the shared resolver, mirroring ``ma_streak``. The
count is derived from the kline series on every run, so it does not depend on
prior runs and a missed or extra run cannot skew it.
"""

from __future__ import annotations

from typing import Any

from core_data import Frequency

from app.services.analysis.ma_cross_streak import cross_state_streak
from app.services.indicators import get_engine, indicator_column
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs.choices import SCOPE_TYPE_OPTIONS
from app.services.scheduler.registry import HitField, ParamField, ParamOption, job_registry
from app.services.scheduler.universe import (
    UniverseMember,
    resolve_universe,
    run_per_instrument,
)

#: Bars fetched beyond what the question needs, so the slow average is warm well
#: before the evaluated tail.
_BARS_PAD = 60


def _bars_needed(slow: int, hi: int) -> int:
    """Bars to fetch so a streak up to *hi* can actually be counted.

    The window silently truncates: with ``slow`` bars consumed warming the
    average, only the remainder carry a state, and a run longer than that is
    reported as exactly the remainder. A job asking for ``[20, 999]`` would then
    report every long-held instrument as the same artificial number -- a wrong
    figure that looks like a real one. So the depth follows the question:
    enough to see ``hi`` bars of state, plus the warm-up and a pad.

    The backend returns what history exists, so asking for more than an
    instrument has costs nothing beyond the request already being made.
    """
    return slow + max(_BARS_PAD, hi + 1)

#: Which cross the job watches, as an operator picks it.
_DIRECTION_OPTIONS = (
    ParamOption(value="golden", label="金叉"),
    ParamOption(value="dead", label="死叉"),
    ParamOption(value="any", label="任一"),
)
_DIRECTIONS = tuple(o.value for o in _DIRECTION_OPTIONS)


def validate(
    *,
    code: str | None = None,
    frequency: str,
    direction: str = "golden",
    fast: int = 20,
    slow: int = 60,
    hit_range: list[int] | tuple[int, int] = (1, 3),
    group_id: int | None = None,
    scope_type: str | None = None,
    codes: list[Any] | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Check and normalise this job's parameters, raising ``ValueError`` on any
    the job cannot run with.

    Called both when a ``scheduled_jobs`` row is saved and at the top of a run,
    so a bad configuration is refused where the operator is looking rather than
    in a log the next morning.
    """
    freq = Frequency(frequency).value

    watched = str(direction or "golden").strip().lower()
    if watched not in _DIRECTIONS:
        raise ValueError(
            f"`direction` must be one of {'/'.join(_DIRECTIONS)} (got '{direction}')"
        )

    fast_period, slow_period = int(fast), int(slow)
    if fast_period < 1:
        raise ValueError("`fast` must be >= 1")
    # Rejected rather than tolerated: the indicator would still compute, but its
    # +1 would mean the shorter average is *below* the longer one, so every
    # "金叉" the job reported would in fact be a dead cross. A wrong label is
    # believed; nothing downstream contradicts it.
    if fast_period >= slow_period:
        raise ValueError(
            f"`fast` must be shorter than `slow` (got fast={fast_period}, slow={slow_period})"
        )

    lo, hi = int(hit_range[0]), int(hit_range[1])
    if lo < 1 or hi < lo:
        raise ValueError("`hit_range` must satisfy 1 <= lo <= hi")

    has_single = bool(code)
    has_universe = group_id is not None or scope_type is not None or bool(codes)
    if has_single and has_universe:
        raise ValueError(
            "ma_cross_streak takes either a `code` or a group/scope/codes target, not both"
        )
    if not has_single and not has_universe:
        raise ValueError("ma_cross_streak requires a `code` or a group/scope/codes target")

    return {
        "freq": freq,
        "direction": watched,
        "fast": fast_period,
        "slow": slow_period,
        "lo": lo,
        "hi": hi,
        "has_single": has_single,
    }


async def _scan_cross(
    ctx: JobContext, member: UniverseMember, freq: str, fast: int, slow: int, hi: int
) -> tuple[str, int, float, float] | None:
    """Read one member and return ``(direction, streak, ma_fast, ma_slow)``.

    ``None`` when the latest bar has no cross state -- too little history to warm
    the slow average -- which is not a streak of zero and must not be reported as
    one.
    """
    df = await ctx.kline.fetch(
        member.code, freq, bars=_bars_needed(slow, hi), market=member.market
    )
    if df is None:
        return None

    frame = df.copy()
    engine = get_engine()
    # Depends on SMA(fast)/SMA(slow); the indicator DAG resolves those, so the
    # averages are read back rather than computed a second time here.
    engine.ma_cross(frame, fast=fast, slow=slow)
    signed = cross_state_streak(frame[indicator_column("ma_cross", fast=fast, slow=slow)])
    # No bar-count guard of its own: "is there enough history" is exactly the
    # question the streak answers with ``None``, and a second threshold here was
    # stricter than the measurement -- a series of exactly ``slow`` bars does
    # yield a determinable state, and would have been skipped.
    if signed is None:
        return None

    ma_fast = frame[indicator_column("sma", period=fast)].iloc[-1]
    ma_slow = frame[indicator_column("sma", period=slow)].iloc[-1]
    return (
        "golden" if signed > 0 else "dead",
        abs(signed),
        round(float(ma_fast), 4),
        round(float(ma_slow), 4),
    )


def _hit(
    member: UniverseMember,
    freq: str,
    fast: int,
    slow: int,
    direction: str,
    streak: int,
    ma_fast: float,
    ma_slow: float,
) -> dict[str, Any]:
    """One matched instrument, carrying enough context to act on without a lookup.

    ``type`` and ``name`` let a consumer route and label the instrument without a
    second query, and still work once the instrument has been deleted.
    ``direction`` is recorded even when the job watches one: with `any` allowed,
    a reader cannot infer it from the job's configuration.
    """
    return {
        "code": member.code,
        "type": member.type,
        "name": member.name,
        "frequency": freq,
        "fast": fast,
        "slow": slow,
        "direction": direction,
        "streak": streak,
        "ma_fast": ma_fast,
        "ma_slow": ma_slow,
    }


@job_registry.job(
    name="ma_cross_streak",
    # 金叉/死叉 is right here where 上穿/跌破 was wrong for `ma_streak`: this
    # measures two averages crossing, which is exactly what those words name.
    label="金叉死叉连续",
    description=(
        "当标的(单个或某分组)的快线相对慢线处于金叉/死叉状态、且已持续 [lo, hi] 根 bar 时告警。"
        "连续=1 表示最新一根刚发生交叉，所以 [1,1] 是“刚叉”，[20,999] 是“叉了很久”。"
    ),
    requires_code=False,
    supports_group=True,
    params=(
        ParamField(
            name="direction",
            label="交叉方向",
            type="enum",
            default="golden",
            options=_DIRECTION_OPTIONS,
            help="golden=快线在慢线上方(金叉后)；dead=快线在慢线下方(死叉后)；any=两者都报。",
        ),
        ParamField(
            name="fast",
            label="快线周期",
            type="int",
            default=20,
            help="较短的 SMA 周期，必须小于慢线周期。",
        ),
        ParamField(
            name="slow",
            label="慢线周期",
            type="int",
            default=60,
            help="较长的 SMA 周期。",
        ),
        ParamField(
            name="hit_range",
            label="连续区间 [lo, hi]",
            type="int_pair",
            default=(1, 3),
            help="交叉状态已持续的根数落在该闭区间时才告警。1 表示最新一根刚交叉。",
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
        # Its own field, not folded into the streak: with `any` the direction
        # varies per instrument within one alert, so it cannot be read off the
        # job's configuration.
        HitField(key="direction", label="方向"),
        # A run of bars means nothing without knowing how long a bar is.
        HitField(key="streak", label="连续", template="{streak} 根{frequency}"),
        # The pair belongs to the averages it describes; two bare number columns
        # would each read as a finding of its own.
        HitField(key="ma_fast", label="快线", template="MA{fast} {ma_fast}"),
        HitField(key="ma_slow", label="慢线", template="MA{slow} {ma_slow}"),
    ),
    name_template="MA{fast}/{slow}{direction}",
    validate_params=validate,
)
async def ma_cross_streak(
    ctx: JobContext,
    _state: dict[str, Any] | None,
    *,
    code: str | None = None,
    frequency: str,
    direction: str = "golden",
    fast: int = 20,
    slow: int = 60,
    hit_range: list[int] | tuple[int, int] = (1, 3),
    group_id: int | None = None,
    scope_type: str | None = None,
    codes: list[Any] | None = None,
    **_: Any,
) -> dict[str, Any]:
    checked = validate(
        code=code,
        frequency=frequency,
        direction=direction,
        fast=fast,
        slow=slow,
        hit_range=hit_range,
        group_id=group_id,
        scope_type=scope_type,
        codes=codes,
    )
    freq = checked["freq"]
    watched = checked["direction"]
    fast_period, slow_period = checked["fast"], checked["slow"]
    lo, hi = checked["lo"], checked["hi"]

    def _matches(found: str, streak: int) -> bool:
        return (watched in ("any", found)) and lo <= streak <= hi

    # --- single-code path (flat payload, as every per-instrument job emits) ---
    if checked["has_single"]:
        (member,) = await resolve_universe(ctx.db, code=str(code))
        scan = await _scan_cross(ctx, member, freq, fast_period, slow_period, hi)
        if scan is None:
            return {"state": {"streak": 0}, "payload": None}
        found, streak, ma_fast, ma_slow = scan
        payload = (
            _hit(member, freq, fast_period, slow_period, found, streak, ma_fast, ma_slow)
            if _matches(found, streak)
            else None
        )
        return {"state": {"direction": found, "streak": streak}, "payload": payload}

    # --- universe path (one aggregated payload over the members) ---
    universe = await resolve_universe(
        ctx.db, scope_type=scope_type, group_id=group_id, codes=codes
    )

    async def _per_code(member: UniverseMember) -> dict[str, Any] | None:
        scan = await _scan_cross(ctx, member, freq, fast_period, slow_period, hi)
        if scan is None:
            return None
        found, streak, ma_fast, ma_slow = scan
        if not _matches(found, streak):
            return None
        return _hit(member, freq, fast_period, slow_period, found, streak, ma_fast, ma_slow)

    payload = await run_per_instrument(universe, _per_code)
    matched = payload["matched_count"] if payload else 0
    return {
        "state": {"scanned": len(universe), "matched_count": matched},
        "payload": payload,
    }
