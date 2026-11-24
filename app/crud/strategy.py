"""CRUD and save-time validation for managed strategies (design D9)."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import unicodedata
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Text, case, delete, func, or_, select, type_coerce, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import set_committed_value

from app.crud.exceptions import ValidationError
from app.crud.strategy_pool import pool_members
from app.models.strategy import (
    DEFAULT_TRIGGER_PARAMS,
    Strategy,
    StrategyDay,
    StrategyPool,
    StrategyPoolMember,
    StrategyRun,
)
from app.services.scheduler.channels import bootstrap_channels, channel_registry
from app.services.scheduler.triggers import build_trigger, parse_clock
from app.services.strategy.momentum import PRESETS, ConfigurationError, CostModel, validate_cutoff

MARKET_TZ = "Asia/Shanghai"
#: ``preset`` (the preset's default pool, D19) is the default when no pool kind is given.
POOL_KINDS = ("preset", "pool")
FILL_PRICES = ("close", "open")
ALERT_MODES = ("every", "on_orders")
TRIGGER_KIND = "fixed_time"
_CLOSE = time(15, 0, 0)
_CUTOFF_WINDOW = timedelta(minutes=5)

#: Every field a strategy definition carries, with its default (None = required).
FIELDS: dict[str, Any] = {
    "name": None,
    "category": None,
    "preset": None,
    "pool_kind": "preset",
    "pool_id": None,
    "start_date": None,
    "initial_capital": None,
    "commission_rate": 0.000085,
    "min_commission": 0.0,
    "slippage_rate": 0.001,
    "lot_size": 100,
    "fill_price": "close",
    "signal_time": "close",
    "trigger_kind": TRIGGER_KIND,
    "trigger_params": DEFAULT_TRIGGER_PARAMS,
    "alert_enabled": False,
    "alert_mode": "every",
    "channels": ["db"],
    "alert_params": {},
    "enabled": True,
}
_REQUIRED = ("name", "preset", "start_date", "initial_capital")

#: Fields whose change discards the stored paper account (design D18). Name, category, alert,
#: schedule and enabled edits keep it; so do membership changes of a pool.
RESET_FIELDS = (
    "preset",
    "pool_kind",
    "pool_id",
    "start_date",
    "initial_capital",
    "commission_rate",
    "min_commission",
    "slippage_rate",
    "lot_size",
    "fill_price",
    "signal_time",
)


_LEGACY_POOL_FIELDS = ("group_id", "pool_codes")


def book_key(values) -> str:
    """sha256 of the reset-relevant definition (a mapping or an object with those attributes)."""
    get = values.get if isinstance(values, dict) else lambda name: getattr(values, name, None)
    canonical = {}
    # Hashed as before pools existed (legacy fields included, no pool_id when unset), so a preset
    # strategy's stored days stay valid; a migrated pool strategy's days are re-keyed. The legacy
    # fields are read only for a legacy kind, so a stale leftover can never change a key.
    legacy = get("pool_kind") in ("group", "list")
    for name in (*RESET_FIELDS, *_LEGACY_POOL_FIELDS):
        value = get(name) if legacy or name not in _LEGACY_POOL_FIELDS else None
        if name == "pool_id" and value is None:
            continue
        if isinstance(value, date):
            value = value.isoformat()
        elif isinstance(value, float) and value.is_integer():
            value = int(value)
        elif name == "pool_codes":
            value = [{"type": str(e["type"]), "code": str(e["code"])} for e in (value or [])]
        canonical[name] = value
    text = json.dumps(canonical, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def market_today() -> date:
    return datetime.now(ZoneInfo(MARKET_TZ)).date()


def _fail(field: str, message: str) -> None:
    raise ValidationError(f"{field}: {message}")


def _trim_category(raw: str) -> str | None:
    """Strip leading/trailing Unicode whitespace and U+FEFF (the set JS ``trim()`` strips once
    control characters are refused), in linear time; an empty result is ``None``."""
    lo, hi = 0, len(raw)
    while lo < hi and (raw[lo].isspace() or raw[lo] == "\ufeff"):
        lo += 1
    while hi > lo and (raw[hi - 1].isspace() or raw[hi - 1] == "\ufeff"):
        hi -= 1
    return raw[lo:hi] or None


def _check_category(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        _fail("category", "must be a string of at most 64 characters or null")
    # On the raw string: trimming first would turn "\n" into a clear and "主力\t" into "主力".
    if any(unicodedata.category(ch) in ("Cc", "Cs") for ch in value):
        _fail("category", "must not contain control characters")
    category = _trim_category(value)
    if category is not None and len(category) > 64:
        _fail("category", "must be at most 64 characters")
    return category


def _choice(field: str, value: Any, options) -> str:
    """A string that must be one of ``options`` (checked as a string first, so JSON objects or
    lists are refused with a field error rather than an unhashable-type crash)."""
    if not isinstance(value, str) or value not in options:
        _fail(field, f"must be one of {', '.join(options)}; got {value!r}")
    return value


def _clock(value: tuple[int, int, int]) -> time:
    return time(*value)


def _check_schedule(signal_time: str, trigger_kind: str, params: Any) -> dict:
    if not isinstance(trigger_kind, str) or trigger_kind != TRIGGER_KIND:
        _fail("trigger_kind", f"strategies run on a daily fixed_time trigger only, got {trigger_kind!r}")
    if not isinstance(params, dict):
        _fail("trigger_params", "must be an object")
    tz = params.get("tz")
    if tz not in (None, "", MARKET_TZ):
        _fail("trigger_params.tz", f"strategy schedules use {MARKET_TZ} (market time); got {tz!r}")
    try:
        build_trigger(trigger_kind, params)
        fire = _clock(parse_clock(params["time"]))
    except Exception as exc:  # noqa: BLE001 - surfaced as a field error
        _fail("trigger_params", f"invalid fixed_time trigger: {exc}")
    if signal_time == "close":
        if fire < _CLOSE:
            _fail("trigger_params.time", "a close signal runs at or after 15:00:00 (Asia/Shanghai)")
    else:
        cut = datetime.combine(date.min, time(*map(int, signal_time.split(":"))))
        end = min(cut + _CUTOFF_WINDOW, datetime.combine(date.min, _CLOSE))
        moment = datetime.combine(date.min, fire)
        if not cut <= moment < end:
            last = (end - timedelta(seconds=1)).time()
            _fail(
                "trigger_params.time",
                f"a {signal_time} cutoff must run within {cut.time():%H:%M:%S}-{last:%H:%M:%S} (Asia/Shanghai)",
            )
    return dict(params)


def _check_pool(values: dict) -> int | None:
    kind = _choice("pool_kind", values["pool_kind"], POOL_KINDS)
    if kind == "preset":
        # The pool is read from the preset at run time; nothing is stored (D19).
        return None
    pool_id = values.get("pool_id")
    if isinstance(pool_id, bool) or not isinstance(pool_id, int):
        _fail("pool_id", "a pool strategy needs a pool id")
    return pool_id


def _number(field: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(field, "must be a number")
    return float(value)


def check_definition(values: dict) -> dict:
    """Validate and normalise a full strategy definition (no database access).

    Pool existence and name uniqueness need a session and are checked by the callers.
    """
    for field in _REQUIRED:
        if values.get(field) in (None, ""):
            _fail(field, "is required")
    out = {k: values[k] if k in values else copy.deepcopy(v) for k, v in FIELDS.items()}
    if out["pool_kind"] is None:
        out["pool_kind"] = "preset"
    name = out["name"]
    if not isinstance(name, str) or not name.strip() or len(name) > 255:
        _fail("name", "must be a non-empty string of at most 255 characters")
    out["name"] = name.strip()
    out["category"] = _check_category(out["category"])
    _choice("preset", out["preset"], tuple(PRESETS))
    out["pool_id"] = _check_pool(out)
    start = out["start_date"]
    if isinstance(start, str):
        try:
            start = date.fromisoformat(start)
        except ValueError:
            _fail("start_date", "must be a date YYYY-MM-DD")
    if not isinstance(start, date):
        _fail("start_date", "must be a date YYYY-MM-DD")
    if start > market_today():
        _fail("start_date", "must not be in the future")
    out["start_date"] = start
    capital = _number("initial_capital", out["initial_capital"])
    if not math.isfinite(capital) or capital <= 0:
        _fail("initial_capital", "must be a finite number > 0")
    out["initial_capital"] = capital
    for field in ("commission_rate", "min_commission", "slippage_rate"):
        out[field] = _number(field, out[field])
    lot = out["lot_size"]
    if isinstance(lot, bool) or not isinstance(lot, int):
        _fail("lot_size", "must be an integer >= 1")
    try:
        CostModel(out["commission_rate"], out["min_commission"], out["slippage_rate"], lot)
    except ConfigurationError as exc:
        field = str(exc).split(" ", 1)[0]
        _fail(field if field in FIELDS else "costs", str(exc))
    _choice("fill_price", out["fill_price"], FILL_PRICES)
    signal_time = out["signal_time"]
    if not isinstance(signal_time, str):
        _fail("signal_time", "must be 'close' or a cutoff HH:MM")
    if signal_time != "close":
        try:
            out["signal_time"] = validate_cutoff(signal_time)
        except ConfigurationError as exc:
            _fail("signal_time", f"must be 'close' or a cutoff 09:31-11:30 / 13:01-14:59 ({exc})")
    out["trigger_params"] = _check_schedule(out["signal_time"], out["trigger_kind"], out["trigger_params"])
    if not isinstance(out["alert_enabled"], bool):
        _fail("alert_enabled", "must be true or false")
    _choice("alert_mode", out["alert_mode"], ALERT_MODES)
    channels = out["channels"]
    if not isinstance(channels, list) or not all(isinstance(c, str) for c in channels):
        _fail("channels", "must be a list of channel names")
    bootstrap_channels()
    unknown = [c for c in channels if not channel_registry.has(c)]
    if unknown:
        _fail("channels", f"unknown channel(s) {', '.join(unknown)}; available: {', '.join(channel_registry.list_names())}")
    out["channels"] = list(dict.fromkeys(channels))
    params = out["alert_params"]
    if not isinstance(params, dict):
        _fail("alert_params", "must be an object")
    extra = sorted(set(params) - {"email_config", "email_to"})
    if extra:
        _fail("alert_params", f"unknown key(s) {', '.join(extra)}; accepted: email_config, email_to")
    if params.get("email_config") is not None and not isinstance(params["email_config"], str):
        _fail("alert_params.email_config", "must be a configuration name")
    to = params.get("email_to")
    if to is not None and not (isinstance(to, str) or (isinstance(to, list) and all(isinstance(x, str) for x in to))):
        _fail("alert_params.email_to", "must be an address or a list of addresses")
    out["alert_params"] = {k: v for k, v in params.items() if v not in (None, "", [])}
    if not isinstance(out["enabled"], bool):
        _fail("enabled", "must be true or false")
    return out


async def _check_db_rules(db: AsyncSession, values: dict, *, user_id: int, current: Strategy | None) -> None:
    clash = await db.scalar(select(Strategy.id).where(Strategy.name == values["name"]))
    if clash is not None and (current is None or clash != current.id):
        _fail("name", f"a strategy named {values['name']!r} already exists")
    if values["pool_kind"] != "pool":
        return
    pool = await db.get(StrategyPool, values["pool_id"])
    if pool is None:
        _fail("pool_id", f"strategy pool {values['pool_id']} does not exist")
    unchanged = (
        current is not None
        and (current.pool_kind, current.pool_id, current.preset) == ("pool", values["pool_id"], values["preset"])
    )
    if unchanged:
        return
    top_k = PRESETS[values["preset"]].top_k
    count = len(await pool_members(db, pool.id))
    if count < top_k:
        _fail("pool_id", f"the preset needs top_k = {top_k} but pool {pool.name!r} has {count} entries")


async def _commit(db: AsyncSession) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        # The checks above raced a concurrent write (pool deleted, name taken).
        await db.rollback()
        raise ValidationError("pool_id: 标的池已被删除或策略名称冲突, 请刷新后重试") from exc


async def create_strategy(db: AsyncSession, values: dict, *, user_id: int) -> Strategy:
    data = check_definition(values)
    await _check_db_rules(db, data, user_id=user_id, current=None)
    strategy = Strategy(**data, created_by=user_id)
    db.add(strategy)
    await _commit(db)
    await db.refresh(strategy)
    return strategy


async def update_strategy(db: AsyncSession, strategy: Strategy, changes: dict, *, user_id: int) -> Strategy:
    merged = {field: getattr(strategy, field) for field in FIELDS}
    merged.update(changes)
    data = check_definition(merged)
    await _check_db_rules(db, data, user_id=user_id, current=strategy)
    reset = book_key(data) != book_key(strategy)
    for field, value in data.items():
        setattr(strategy, field, value)
    strategy.group_id, strategy.pool_codes = None, []
    if reset:
        # A reset-relevant edit discards the paper account in the same transaction (D18).
        await db.execute(delete(StrategyDay).where(StrategyDay.strategy_id == strategy.id))
    await _commit(db)
    await db.refresh(strategy)
    return strategy


async def list_strategies(db: AsyncSession) -> list[Strategy]:
    return list((await db.execute(select(Strategy).order_by(Strategy.id))).scalars())


async def get_strategy(db: AsyncSession, strategy_id: int) -> Strategy | None:
    return await db.get(Strategy, strategy_id)


async def delete_strategy(db: AsyncSession, strategy: Strategy) -> None:
    await db.delete(strategy)
    await db.commit()


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def request_run(db: AsyncSession, strategy: Strategy) -> datetime:
    """Record a run-now request (server clock, naive UTC like the other timestamps).

    One conditional UPDATE, so concurrent requests can never move the stamp backwards (an
    earlier request committing last would otherwise replace a later one, and a run serving the
    older stamp would clear it, losing the newer request). Returns the stored stamp — the one
    the caller's request is served under.
    """
    now = _utcnow()
    stored = await db.scalar(
        update(Strategy)
        .where(Strategy.id == strategy.id)
        .values(
            run_requested_at=case(
                (or_(Strategy.run_requested_at.is_(None), Strategy.run_requested_at < now), now),
                else_=Strategy.run_requested_at,
            )
        )
        .returning(Strategy.run_requested_at)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    set_committed_value(strategy, "run_requested_at", stored)
    return stored


def _json_scalar(value: Any, json_type: str | None) -> Any:
    """A ``json_extract`` result as ``json.loads`` would have produced it (SQLite returns booleans as
    0/1 and objects/arrays as JSON text)."""
    if json_type in ("object", "array"):
        return json.loads(value)
    if json_type == "true":
        return True
    if json_type == "false":
        return False
    return value


async def list_runs(
    db: AsyncSession, strategy_id: int, *, limit: int = 50, before: int | None = None, trigger: str | None = None
) -> list[tuple[StrategyRun, Any]]:
    """``(run, headline)`` newest first; the run's ``result`` JSON is not loaded (deferred), only its
    ``headline`` is extracted — the same value as ``(run.result or {}).get("headline")``. A ``result``
    that is not valid JSON text (hand-edited) reads as no headline instead of failing the page:
    SQLite's ``CASE`` only evaluates ``json_extract`` once ``json_valid`` holds."""
    valid = func.json_valid(StrategyRun.result)
    stmt = (
        select(
            StrategyRun,
            case((valid, func.json_extract(StrategyRun.result, "$.headline")), else_=None),
            case((valid, func.json_type(StrategyRun.result, "$.headline")), else_=None),
        )
        .options(defer(StrategyRun.result))
        .where(StrategyRun.strategy_id == strategy_id)
    )
    if before is not None:
        stmt = stmt.where(StrategyRun.id < before)
    if trigger is not None:
        stmt = stmt.where(StrategyRun.trigger == trigger)
    stmt = stmt.order_by(StrategyRun.id.desc()).limit(limit)
    return [(run, _json_scalar(value, kind)) for run, value, kind in (await db.execute(stmt)).all()]


async def get_run(db: AsyncSession, strategy_id: int, run_id: int) -> StrategyRun | None:
    run = await db.get(StrategyRun, run_id)
    if run is None or run.strategy_id != strategy_id:
        return None
    return run


async def last_runs(db: AsyncSession, strategy_ids: list[int]) -> dict[int, StrategyRun]:
    """The newest run of each strategy (for the list view), in one query; ``result`` is deferred
    (never loaded: the summary does not show it)."""
    if not strategy_ids:
        return {}
    newest = (
        select(func.max(StrategyRun.id))
        .where(StrategyRun.strategy_id.in_(strategy_ids))
        .group_by(StrategyRun.strategy_id)
    )
    stmt = select(StrategyRun).options(defer(StrategyRun.result)).where(StrategyRun.id.in_(newest))
    return {run.strategy_id: run for run in (await db.execute(stmt)).scalars()}


async def latest_day(db: AsyncSession, strategy_id: int) -> StrategyDay | None:
    return await db.scalar(
        select(StrategyDay).where(StrategyDay.strategy_id == strategy_id).order_by(StrategyDay.date.desc()).limit(1)
    )


async def list_days(db: AsyncSession, strategy_id: int, *, limit: int | None = None) -> list[StrategyDay]:
    """Stored days in date order (the last ``limit`` when given)."""
    stmt = select(StrategyDay).where(StrategyDay.strategy_id == strategy_id).order_by(StrategyDay.date.desc())
    if limit is not None:
        stmt = stmt.limit(limit)
    return list(reversed(list((await db.execute(stmt)).scalars())))


async def list_day_views_raw(db: AsyncSession, strategy_id: int, *, limit: int | None = None) -> list[Any]:
    """The stored days' ``view`` JSON in date order (the last ``limit`` when given), as read: the
    text is not decoded here (``state`` is not read at all), so the caller can decode it off the
    event loop."""
    stmt = (
        select(type_coerce(StrategyDay.view, Text))
        .where(StrategyDay.strategy_id == strategy_id)
        .order_by(StrategyDay.date.desc())
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    return list(reversed(list((await db.execute(stmt)).scalars())))


def _valid_nav(value: Any) -> float | None:
    """The NAV when usable (finite and positive, the browser's ``isValidNav``), else None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    value = float(value)
    return value if math.isfinite(value) and value > 0 else None


def _ratio_return(end: float, start: float | None) -> float | None:
    """``end / start - 1`` when finite (extreme hand-edited NAVs can overflow), else None."""
    if start is None:
        return None
    value = end / start - 1
    return value if math.isfinite(value) else None


def _month_bounds(today: date) -> tuple[date, date]:
    start = today.replace(day=1)
    return start, (start + timedelta(days=32)).replace(day=1)


async def strategy_returns(
    db: AsyncSession, strategy_ids: list[int], *, today: date | None = None
) -> dict[int, dict]:
    """strategy id → the list's latest-day and month-to-date returns, in one query.

    Same convention as the browser's ``periodReturns`` (``utils/navStats.ts``): only valid NAVs
    count, and the account starts from NAV 1.0 before its first stored day. ``day`` is the latest
    stored day against the one before it (or 1.0); ``month`` is the latest day of the current month
    against the last day before the month (or 1.0), None when the month has no stored day yet.
    Each value is one or two index lookups on ``uq_strategy_days_strategy_date`` (scalar columns
    only: ``state``/``view`` are never read)."""
    if not strategy_ids:
        return {}
    today = today or market_today()
    month_start, next_month = _month_bounds(today)
    valid = (StrategyDay.nav > 0, StrategyDay.nav < 1e308)

    def newest(column, *conditions, offset: int = 0):
        stmt = (
            select(column)
            .where(StrategyDay.strategy_id == Strategy.id, *valid, *conditions)
            .order_by(StrategyDay.date.desc())
            .limit(1)
        )
        if offset:
            stmt = stmt.offset(offset)
        return stmt.correlate(Strategy).scalar_subquery()

    before_next = StrategyDay.date < next_month
    stmt = select(
        Strategy.id,
        newest(StrategyDay.date, before_next).label("last_date"),
        newest(StrategyDay.nav, before_next).label("last_nav"),
        newest(StrategyDay.nav, before_next, offset=1).label("prev_nav"),
        newest(StrategyDay.nav, StrategyDay.date < month_start).label("start_nav"),
    ).where(Strategy.id.in_(strategy_ids))
    period = f"{today.year:04d}-{today.month:02d}"
    # A strategy deleted meanwhile still gets the empty form (the API type is never null).
    out: dict[int, dict] = {
        sid: {"day": None, "day_as_of": None, "day_is_today": False, "month": None, "month_period": period}
        for sid in strategy_ids
    }
    for sid, last_date, last_nav, prev_nav, start_nav in (await db.execute(stmt)).all():
        last = _valid_nav(last_nav)
        day = month = None
        if last is not None and last_date is not None:
            day = _ratio_return(last, _valid_nav(prev_nav) if prev_nav is not None else 1.0)
            if last_date >= month_start:
                month = _ratio_return(last, _valid_nav(start_nav) if start_nav is not None else 1.0)
        has_day = last is not None and last_date is not None
        out[sid] = {
            "day": day,
            "day_as_of": last_date.isoformat() if has_day else None,
            "day_is_today": has_day and last_date == today,
            "month": month,
            "month_period": period,
        }
    return out


async def pool_sizes(db: AsyncSession, pool_ids: list[int]) -> dict[int, int]:
    """pool id → member count, in one query (pools without members are absent)."""
    if not pool_ids:
        return {}
    stmt = (
        select(StrategyPoolMember.pool_id, func.count())
        .where(StrategyPoolMember.pool_id.in_(pool_ids))
        .group_by(StrategyPoolMember.pool_id)
    )
    return {pid: n for pid, n in (await db.execute(stmt)).all()}

