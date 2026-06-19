"""Built-in job: scan a ``(type, code)`` universe and persist trend streaks.

For each instrument in its universe this job fetches the 2h/daily/weekly/monthly
klines, computes the signed trend streaks via :func:`compute_trend_streak`, and
upserts one row per ``(type, code)`` into ``trend_state``. It is idempotent: the
streaks are recomputed from klines each run, so a missed or extra run cannot skew
them. Instruments whose daily frame is empty are skipped.

The universe is resolved from the instruments table (distinct across users) and
narrowed by optional params: ``scope_type`` (one instrument type), ``group_id``
(members of a group), or an explicit ``codes`` list of ``{"type", "code"}``.
"""

from __future__ import annotations

from typing import Any

from core_data import Frequency
from sqlalchemy import select

from app.crud.trend_state import upsert_trend_state
from app.models.instrument import Instrument, InstrumentGroupLink
from app.services.analysis.trend_streak import compute_trend_streak
from app.services.indicators import MIN_BARS
from app.services.scheduler.context import JobContext
from app.services.scheduler.registry import job_registry

#: Timeframes computed per instrument, in ``compute_trend_streak`` argument order.
_FREQUENCIES: tuple[str, str, str, str] = (
    Frequency.HOUR_2.value,
    Frequency.DAILY.value,
    Frequency.WEEKLY.value,
    Frequency.MONTHLY.value,
)
#: Bars fetched per frequency. Generous so the slower MAs warm up when history
#: allows; short-history frames simply leave that timeframe ``None``.
_BARS = MIN_BARS + 60


def _normalise_codes(codes: list[Any]) -> list[tuple[str, str]]:
    """Coerce an explicit ``codes`` param into ``(type, code)`` pairs."""
    out: list[tuple[str, str]] = []
    for item in codes:
        if isinstance(item, dict):
            out.append((str(item["type"]), str(item["code"])))
        else:
            type_value, code = item
            out.append((str(type_value), str(code)))
    return out


async def _resolve_universe(
    ctx: JobContext,
    *,
    scope_type: str | None,
    group_id: int | None,
    codes: list[Any] | None,
) -> list[tuple[str, str]]:
    """Resolve the ``(type, code)`` universe from params or the instruments table."""
    if codes:
        return _normalise_codes(codes)

    stmt = select(Instrument.type, Instrument.code).distinct()
    if group_id is not None:
        stmt = stmt.join(
            InstrumentGroupLink,
            InstrumentGroupLink.instrument_id == Instrument.id,
        ).where(InstrumentGroupLink.group_id == int(group_id))
    if scope_type is not None:
        stmt = stmt.where(Instrument.type == str(scope_type))

    rows = (await ctx.db.execute(stmt)).all()
    return [(str(type_value), str(code)) for type_value, code in rows]


@job_registry.job(
    name="trend_streak_scan",
    description="Scan a (type, code) universe and upsert multi-timeframe trend streaks.",
)
async def trend_streak_scan(
    ctx: JobContext,
    _state: dict[str, Any] | None,
    *,
    scope_type: str | None = None,
    group_id: int | None = None,
    codes: list[Any] | None = None,
    **_: Any,
) -> dict[str, Any]:
    universe = await _resolve_universe(
        ctx, scope_type=scope_type, group_id=group_id, codes=codes
    )

    upserted = 0
    skipped = 0
    for type_value, code in universe:
        frames = [await ctx.kline.fetch(code, freq, bars=_BARS) for freq in _FREQUENCIES]
        streak = compute_trend_streak(frames[0], frames[1], frames[2], frames[3])
        if streak is None:
            skipped += 1
            continue
        await upsert_trend_state(ctx.db, type_value, code, streak)
        upserted += 1

    return {"state": {"upserted": upserted, "skipped": skipped}, "payload": None}
