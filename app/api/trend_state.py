"""Read API for the market-global ``trend_state`` table.

Surfaces the latest multi-timeframe trend streaks computed by the
``trend_streak_scan`` scheduler job so the frontend "筛选" page can range-filter
instruments by a timeframe's signed streak (e.g. "futures trending up >= 10
days"). Names are enriched from the requesting user's own instrument list,
falling back to the bare code for not-yet-tracked symbols.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, field_serializer
from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_db
from app.crud.group import BLACKLIST_GROUP_NAME, blacklisted_futures_codes, get_group, list_group_instruments
from app.crud.trend_state import filter_by_streak
from app.models.instrument import Instrument, InstrumentType
from app.models.instrument import Group as InstrumentGroup
from app.models.trend_state import TrendState
from app.models.user import User
from app.services.futures import classify_future_category

router = APIRouter(prefix="/trend-states", tags=["trend-states"])

#: Selectable timeframes and the ``TrendState`` streak column each maps to.
_TIMEFRAME_COLUMNS = {
    "2h": "streak_2h",
    "1d": "streak_1d",
    "1w": "streak_1w",
    "1M": "streak_1m",
}


class TrendStateItem(BaseModel):
    type: str
    code: str
    name: str
    as_of: datetime
    streak_2h: int | None
    streak_1d: int | None
    streak_1w: int | None
    streak_1m: int | None
    s_2h: float | None
    s_1d: float | None
    s_1w: float | None
    s_1m: float | None
    ma20_2h: float | None
    ma20_1d: float | None
    ma20_1w: float | None
    ma20_1m: float | None
    ma60_2h: float | None
    ma60_1d: float | None
    ma60_1w: float | None
    ma60_1m: float | None

    @field_serializer(
        "s_2h", "s_1d", "s_1w", "s_1m",
        "ma20_2h", "ma20_1d", "ma20_1w", "ma20_1m",
        "ma60_2h", "ma60_1d", "ma60_1w", "ma60_1m",
    )
    def _round_angles(self, value: float | None) -> float | None:
        """Trim the stored slope/angle floats to 2 decimals for the response."""
        return round(value, 2) if value is not None else None


class TrendStateResponse(BaseModel):
    timeframe: str
    count: int
    results: list[TrendStateItem]


async def _name_map(
    session: AsyncSession, user_id: int, rows: list[TrendState]
) -> dict[tuple[str, str], str]:
    """Resolve display names from the user's own instruments, keyed by (type, code)."""
    if not rows:
        return {}
    pairs = {(row.type, row.code) for row in rows}
    result = await session.execute(
        select(Instrument.type, Instrument.code, Instrument.name).where(
            Instrument.user_id == user_id,
            tuple_(Instrument.type, Instrument.code).in_(list(pairs)),
        )
    )
    return {(str(t), c): n for t, c, n in result.all()}


def _empty_response(timeframe: str) -> TrendStateResponse:
    return TrendStateResponse(timeframe=timeframe, count=0, results=[])


async def _resolve_group_filter(
    session: AsyncSession,
    user: User,
    group_id: int | None,
    selected_type: InstrumentType | None,
) -> tuple[InstrumentGroup | None, InstrumentType | None, set[str] | None, bool]:
    """Resolve optional group filtering and whether response should be empty.

    Returns ``(group, effective_type, allowed_codes, force_empty)``.
    """
    if group_id is None:
        return None, selected_type, None, False

    group = await get_group(session, user.id, group_id)
    # Non-owned/nonexistent groups are treated as empty filters.
    if group is None:
        return None, selected_type, None, True

    # Product rule: blacklist group never yields visible trend rows.
    if group.type == InstrumentType.FUTURES and group.name == BLACKLIST_GROUP_NAME:
        return group, selected_type, set(), True

    # Groups are type-scoped; mismatched type selection yields empty results.
    if selected_type is not None and group.type != selected_type:
        return group, selected_type, set(), True

    members = await list_group_instruments(session, group)
    allowed_codes = {inst.code for inst in members}
    if not allowed_codes:
        return group, group.type, allowed_codes, True
    return group, (selected_type or group.type), allowed_codes, False


@router.get("", response_model=TrendStateResponse)
async def list_trend_states(
    timeframe: str = Query("1d"),
    type: InstrumentType | None = Query(None),
    group_id: int | None = Query(None),
    min_streak: int | None = Query(None),
    max_streak: int | None = Query(None),
    order: str = Query("desc", pattern="^(asc|desc)$"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TrendStateResponse:
    if timeframe not in _TIMEFRAME_COLUMNS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"unknown timeframe '{timeframe}' (use one of {sorted(_TIMEFRAME_COLUMNS)})",
        )

    _, effective_type, allowed_codes, force_empty = await _resolve_group_filter(
        db,
        current_user,
        group_id,
        type,
    )
    if force_empty:
        return _empty_response(timeframe)

    rows = await filter_by_streak(
        db,
        timeframe=timeframe,
        min_streak=min_streak,
        max_streak=max_streak,
        type=effective_type,
    )

    if allowed_codes is not None:
        rows = [r for r in rows if r.code in allowed_codes]

    # Futures are shown as their index contract only (XX8888): the continuous and
    # dated mains track the same trend but churn on rollover. This guards the
    # display even if the table still holds non-index rows from an older scan.
    futures = InstrumentType.FUTURES.value
    rows = [
        r
        for r in rows
        if r.type != futures or classify_future_category(r.code) == "index"
    ]

    # Drop futures contracts the user has blacklisted (their conventional 黑名单
    # futures group), so the 趋势筛选 page never surfaces instruments they have
    # explicitly muted. Non-futures rows are unaffected.
    blacklist = await blacklisted_futures_codes(db, current_user.id)
    if blacklist:
        rows = [r for r in rows if not (r.type == futures and r.code in blacklist)]

    # Sort by the selected timeframe's streak, nulls last, so the strongest
    # trends surface first (or weakest when ascending).
    column = _TIMEFRAME_COLUMNS[timeframe]
    reverse = order == "desc"

    def sort_key(row: TrendState) -> tuple[int, int]:
        value = getattr(row, column)
        if value is None:
            return (1, 0)  # nulls always last regardless of direction
        return (0, -value if reverse else value)

    rows.sort(key=sort_key)

    names = await _name_map(db, current_user.id, rows)
    items = [
        TrendStateItem(
            type=row.type,
            code=row.code,
            name=names.get((row.type, row.code), row.code),
            as_of=row.as_of,
            streak_2h=row.streak_2h,
            streak_1d=row.streak_1d,
            streak_1w=row.streak_1w,
            streak_1m=row.streak_1m,
            s_2h=row.s_2h,
            s_1d=row.s_1d,
            s_1w=row.s_1w,
            s_1m=row.s_1m,
            ma20_2h=row.ma20_2h,
            ma20_1d=row.ma20_1d,
            ma20_1w=row.ma20_1w,
            ma20_1m=row.ma20_1m,
            ma60_2h=row.ma60_2h,
            ma60_1d=row.ma60_1d,
            ma60_1w=row.ma60_1w,
            ma60_1m=row.ma60_1m,
        )
        for row in rows
    ]
    return TrendStateResponse(timeframe=timeframe, count=len(items), results=items)
