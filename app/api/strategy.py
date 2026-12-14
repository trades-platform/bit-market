"""Admin endpoints for managed momentum strategies (design D12).

Reads need an authenticated caller; writes need write scope. Strategies are global (like
scheduled jobs), and so are the strategy pools they run on. The history view reads
the stored daily states (design D18); the web process never computes a strategy.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.crud import strategy as strategy_crud
from app.crud.exceptions import ValidationError
from app.models.instrument import InstrumentType
from app.models.strategy import Strategy, StrategyPool, StrategyRun
from app.models.user import User
from app.services.scheduler.channels import bootstrap_channels, channel_registry
from app.services.strategy.momentum import PRESET_FAMILY_LABELS, PRESETS
from app.services.strategy.presentation import HIT_FIELDS, JOB_NAME, ROLE_LABELS, history_json
from app.services.strategy.runtime import POOL_NAMES_MAX_ENTRIES, pool_entry_names, preset_pools_members

router = APIRouter(prefix="/strategies", tags=["strategies"])

Db = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]

MAX_HISTORY_DAYS = 2000


class StrategyCreate(BaseModel):
    name: Any = None
    category: Any = None
    preset: Any = None
    pool_kind: Any = None
    pool_id: Any = None
    start_date: Any = None
    initial_capital: Any = None
    commission_rate: Any = None
    min_commission: Any = None
    slippage_rate: Any = None
    lot_size: Any = None
    fill_price: Any = None
    signal_time: Any = None
    trigger_kind: Any = None
    trigger_params: Any = None
    alert_enabled: Any = None
    alert_mode: Any = None
    channels: Any = None
    alert_params: Any = None
    enabled: Any = None


def _unprocessable(exc: Exception) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


def _iso(value: date | datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _run_summary(run: StrategyRun | None) -> dict | None:
    if run is None:
        return None
    return {
        "id": run.id,
        "trigger": run.trigger,
        "status": run.status,
        "error": run.error,
        "as_of": _iso(run.as_of),
        "signal_basis": run.signal_basis,
        "nav": run.nav,
        "finished_at": _iso(run.finished_at),
        "alert_status": run.alert_status,
    }


def _strategy_dict(
    row: Strategy,
    pool: StrategyPool | None,
    pool_size: int | None,
    last_run: StrategyRun | None,
    returns: dict | None,
) -> dict:
    return {
        "id": row.id,
        **{field: getattr(row, field) for field in strategy_crud.FIELDS},
        "start_date": _iso(row.start_date),
        "run_requested_at": _iso(row.run_requested_at),
        "last_run_at": _iso(row.last_run_at),
        "created_by": row.created_by,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "pool_name": pool.name if pool is not None else None,
        "pool_size": pool_size if pool is not None else None,
        "pool_missing": row.pool_kind == "pool" and pool is None,
        "last_run": _run_summary(last_run),
        "returns": returns,
    }


async def _strategies_out(db: AsyncSession, rows: list[Strategy], last: dict[int, StrategyRun]) -> list[dict]:
    """The API form of ``rows``: their pools, member counts and returns read in one query each."""
    pool_ids = sorted({r.pool_id for r in rows if r.pool_id is not None})
    pools = (
        {p.id: p for p in (await db.execute(select(StrategyPool).where(StrategyPool.id.in_(pool_ids)))).scalars()}
        if pool_ids else {}
    )
    sizes = await strategy_crud.pool_sizes(db, list(pools))
    returns = await strategy_crud.strategy_returns(db, [r.id for r in rows])
    out = []
    for r in rows:
        pool = pools.get(r.pool_id) if r.pool_id is not None else None
        size = sizes.get(pool.id, 0) if pool is not None else None
        out.append(_strategy_dict(r, pool, size, last.get(r.id), returns.get(r.id)))
    return out


async def _strategy_out(db: AsyncSession, row: Strategy, last_run: StrategyRun | None = None) -> dict:
    return (await _strategies_out(db, [row], {row.id: last_run} if last_run is not None else {}))[0]


def _run_out(run: StrategyRun, *, full: bool, headline: Any = None) -> dict:
    """``full`` adds the stored ``result``; otherwise ``headline`` (read without loading ``result``,
    see ``strategy_crud.list_runs``) is given by the caller."""
    out = {
        "id": run.id,
        "strategy_id": run.strategy_id,
        "trigger": run.trigger,
        "served_request_at": _iso(run.served_request_at),
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "duration_ms": run.duration_ms,
        "status": run.status,
        "error": run.error,
        "as_of": _iso(run.as_of),
        "signal_basis": run.signal_basis,
        "late": run.late,
        "outcome": run.outcome,
        "portfolio_value": run.portfolio_value,
        "nav": run.nav,
        "cash": run.cash,
        "target_cash_weight": run.target_cash_weight,
        "actual_cash_weight": run.actual_cash_weight,
        "order_count": run.order_count,
        "alert_status": run.alert_status,
        "alert_channels": run.alert_channels or {},
        "run_kind": run.run_kind,
        "days_committed": run.days_committed,
        "committed_through": _iso(run.committed_through),
    }
    if full:
        out["result"] = run.result or {}
    else:
        out["headline"] = headline
    return out


async def _get_or_404(db: AsyncSession, strategy_id: int) -> Strategy:
    row = await strategy_crud.get_strategy(db, strategy_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Strategy not found")
    return row


@router.get("/meta")
async def get_meta(db: Db, user: CurrentUser):
    bootstrap_channels()
    presets = []
    pools = await preset_pools_members(db, list(PRESETS), user_id=user.id)
    for key, preset in PRESETS.items():
        roles = []
        blend = {c.name: c for c in getattr(preset.signal, "components", ())}
        for name, role in preset.signal.named_roles:
            entry = {"name": name, "label": ROLE_LABELS.get(name, name), "scorer": role.scorer,
                     "n": role.n, "params": dict(role.params), "minimum": role.minimum,
                     "maximum": role.maximum if role.capped else None}
            if name in blend:
                # A blend component: "rank" ones enter the combined (z-sum) score with their weight.
                entry |= {"kind": blend[name].kind, "weight": blend[name].weight}
            roles.append(entry)
        presets.append({
            "key": key, "label": preset.label, "help": preset.help, "top_k": preset.top_k,
            "family": preset.family, "family_label": PRESET_FAMILY_LABELS.get(preset.family, ""),
            "hold": {"min_hold": getattr(preset.hold, "min_hold", 0),
                     "force_sell_rank": getattr(preset.hold, "force_sell_rank", 0)},
            "history": preset.history, "roles": roles,
            # The default pool (pool_kind = preset), in source order, named from the caller's own
            # catalog (else the preset label): the editor shows these names as the caller's.
            "pool": [
                {"type": m.type, "code": m.code, "name": m.name}
                for m in pools[key]
            ],
        })
    return {
        "presets": presets,
        "preset_families": [
            {"key": k, "label": v} for k, v in PRESET_FAMILY_LABELS.items()
            if any(p.family == k for p in PRESETS.values())
        ],
        "trigger_kinds": [strategy_crud.TRIGGER_KIND],
        "channels": channel_registry.list_names(),
        "defaults": {k: v for k, v in strategy_crud.FIELDS.items() if v is not None},
        "alert_presentation": {
            "job_name": JOB_NAME,
            "hit_fields": [{"name": f.key, "label": f.label, "template": f.template} for f in HIT_FIELDS],
        },
    }


class PoolNameEntry(BaseModel):
    type: InstrumentType
    #: Any string: a blank or over-long code is reported as that entry's ``invalid`` status, so one
    #: bad entry never fails the whole batch.
    code: str


class PoolNamesRequest(BaseModel):
    entries: list[PoolNameEntry] = Field(max_length=POOL_NAMES_MAX_ENTRIES)


@router.post("/pool-names")
async def pool_names(body: PoolNamesRequest, db: Db, user: CurrentUser):
    """Display names for list-pool entries, for the editor (read-only; read scope suffices).

    The caller's own catalog name, else a preset label, else the quote chain (bounded in size and
    time, off the event loop). Each entry carries ``name`` (null when none is known) and
    ``status``: ``ok``, ``not_found``, ``unavailable`` (the quote was busy/timed out/failed: ask
    again later) or ``invalid`` (blank or longer than 32). Never writes the catalog. A POST only
    because the entries are a list of pairs; an unknown type or more than 200 entries is a 422.
    """
    rows = await pool_entry_names(db, [(e.type.value, e.code) for e in body.entries], user_id=user.id)
    return {"entries": [{"type": t, "code": c, "name": n, "status": st} for t, c, n, st in rows]}


@router.get("")
async def list_strategies(db: Db, user: CurrentUser):
    rows = await strategy_crud.list_strategies(db)
    last = await strategy_crud.last_runs(db, [r.id for r in rows])
    return await _strategies_out(db, rows, last)


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_write)])
async def create_strategy(
    body: StrategyCreate, db: Db, user: CurrentUser
):
    values = {k: v for k, v in body.model_dump().items() if v is not None}
    try:
        row = await strategy_crud.create_strategy(db, values, user_id=user.id)
    except ValidationError as exc:
        raise _unprocessable(exc) from exc
    return await _strategy_out(db, row)


@router.get("/{strategy_id}")
async def get_strategy(strategy_id: int, db: Db, user: CurrentUser):
    row = await _get_or_404(db, strategy_id)
    last = await strategy_crud.last_runs(db, [row.id])
    return await _strategy_out(db, row, last.get(row.id))


@router.put("/{strategy_id}", dependencies=[Depends(require_write)])
async def update_strategy(
    strategy_id: int, body: StrategyCreate, db: Db,
    user: CurrentUser,
):
    row = await _get_or_404(db, strategy_id)
    changes = body.model_dump(exclude_unset=True)
    try:
        row = await strategy_crud.update_strategy(db, row, changes, user_id=user.id)
    except ValidationError as exc:
        raise _unprocessable(exc) from exc
    return await _strategy_out(db, row)


@router.delete("/{strategy_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_write)])
async def delete_strategy(strategy_id: int, db: Db, user: CurrentUser):
    row = await _get_or_404(db, strategy_id)
    await strategy_crud.delete_strategy(db, row)


@router.post("/{strategy_id}/run", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_write)])
async def run_now(strategy_id: int, db: Db, user: CurrentUser):
    """Request a run; the scheduler process executes it within about a minute (enabled or not)."""
    row = await _get_or_404(db, strategy_id)
    requested = await strategy_crud.request_run(db, row)
    return {"requested_at": requested.isoformat()}


@router.get("/{strategy_id}/runs")
async def list_runs(
    strategy_id: int,
    db: Db,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: Annotated[int | None, Query(ge=1)] = None,
    trigger: Annotated[str | None, Query(pattern="^(schedule|manual)$")] = None,
):
    await _get_or_404(db, strategy_id)
    runs = await strategy_crud.list_runs(db, strategy_id, limit=limit, before=before, trigger=trigger)
    return {
        "runs": [_run_out(r, full=False, headline=headline) for r, headline in runs],
        "next_before": runs[-1][0].id if len(runs) == limit else None,
    }


@router.get("/{strategy_id}/runs/{run_id}")
async def get_run(
    strategy_id: int, run_id: int, db: Db, user: CurrentUser
):
    await _get_or_404(db, strategy_id)
    run = await strategy_crud.get_run(db, strategy_id, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found for this strategy")
    return _run_out(run, full=True)


@router.get("/{strategy_id}/history")
async def get_history(
    strategy_id: int,
    db: Db,
    user: CurrentUser,
    # A window asks for one day more than it shows (to learn whether earlier days exist), hence + 1.
    # Omitted = every stored day, however many.
    days: Annotated[int | None, Query(ge=1, le=MAX_HISTORY_DAYS + 1)] = None,
):
    """The stored daily states (D18): no market data is fetched; ``null`` before the first run.

    Only the ``view`` column is read (raw zlib-compressed BLOBs or legacy JSON text); decompression,
    decoding, the columnar build and encoding run in a thread (CPU-bound on a long history), and the
    body is returned as is (no ``jsonable_encoder`` pass).
    """
    await _get_or_404(db, strategy_id)
    raw = await strategy_crud.list_day_views_raw(db, strategy_id, limit=days)
    body = await asyncio.to_thread(history_json, strategy_id, raw)
    return Response(content=body, media_type="application/json")
