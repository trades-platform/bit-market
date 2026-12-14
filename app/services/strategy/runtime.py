"""I/O glue between a stored strategy and the pure momentum core (design D5, D6, D14, D18).

Resolves the pool, checks identities, fetches forward-adjusted daily bars (and, for a cutoff
strategy, only today's minute bars) directly from the market-data provider — no kline cache —
applies the trading-day and minute-staleness rules, then either bootstraps (a full replay from the
start date, when nothing is stored) or advances the stored book over the new days only. Which of
the computed days may be committed follows the commit rule of D18.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time as _time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import structlog
from core_data import get_quote as fetch_quote
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.strategy_pool import pool_members
from app.models.instrument import Instrument
from app.models.strategy import StrategyPool
from app.services.market_routing import market_for
from app.services.scheduler.universe import UniverseMember
from app.services.strategy.momentum import (
    PRESETS,
    BookState,
    CostModel,
    Decision,
    Order,
    ReplayResult,
    StrategyError,
    Timing,
    TodayBars,
    advance,
    get_preset,
    replay,
    synthesize_today,
)
from app.services.strategy.momentum.jsonable import to_jsonable

MARKET_TZ = ZoneInfo("Asia/Shanghai")
logger = structlog.get_logger(__name__)
_OPEN = time(9, 30)
_LUNCH_START, _LUNCH_END = time(11, 30), time(13, 1)
_CLOSE = time(15, 0)
#: Re-reads of members whose minute bars lag the synthesis boundary (D14).
MINUTE_REREADS = 2
MINUTE_REREAD_DELAY = 10.0


class StrategyRunError(StrategyError):
    """The strategy cannot be evaluated with the data at hand (pool, identity, missing data)."""


def market_now() -> datetime:
    """Asia/Shanghai wall clock, naive."""
    return datetime.now(MARKET_TZ).replace(tzinfo=None)


@dataclass(frozen=True)
class StrategySpec:
    """The fields of a stored strategy that drive an evaluation (a run's config snapshot)."""

    id: int
    name: str
    preset: str
    pool_kind: str
    pool_id: int | None
    start_date: date
    initial_capital: float
    commission_rate: float
    min_commission: float
    slippage_rate: float
    lot_size: int
    fill_price: str
    signal_time: str

    @classmethod
    def from_row(cls, row) -> StrategySpec:
        """Re-validate the stored definition (it may have been edited in the database) and build
        the spec; an invalid definition raises :class:`StrategyRunError`."""
        return cls.from_definition(row.id, validated_definition(row))

    @classmethod
    def from_definition(cls, strategy_id: int, data: Mapping) -> StrategySpec:
        """From a definition already normalised by ``check_definition`` (no coercion here)."""
        return cls(
            id=strategy_id,
            name=data["name"],
            preset=data["preset"],
            pool_kind=data["pool_kind"],
            pool_id=data["pool_id"],
            start_date=data["start_date"],
            initial_capital=data["initial_capital"],
            commission_rate=data["commission_rate"],
            min_commission=data["min_commission"],
            slippage_rate=data["slippage_rate"],
            lot_size=data["lot_size"],
            fill_price=data["fill_price"],
            signal_time=data["signal_time"],
        )

    @property
    def book_key(self) -> str:
        """The reset-relevant definition hash stored days are computed under (D18)."""
        from app.crud.strategy import book_key

        return book_key(
            {
                "preset": self.preset,
                "pool_kind": self.pool_kind,
                "pool_id": self.pool_id,
                "start_date": self.start_date,
                "initial_capital": self.initial_capital,
                "commission_rate": self.commission_rate,
                "min_commission": self.min_commission,
                "slippage_rate": self.slippage_rate,
                "lot_size": self.lot_size,
                "fill_price": self.fill_price,
                "signal_time": self.signal_time,
            }
        )

    @property
    def cutoff(self) -> str | None:
        return None if self.signal_time == "close" else self.signal_time

    @property
    def costs(self) -> CostModel:
        return CostModel(self.commission_rate, self.min_commission, self.slippage_rate, self.lot_size)

    @property
    def timing(self) -> Timing:
        return Timing.close(self.fill_price) if self.cutoff is None else Timing.at(self.cutoff)

    def snapshot(self) -> dict:
        return to_jsonable(
            {
                "preset": self.preset,
                "pool_kind": self.pool_kind,
                "pool_id": self.pool_id,
                "start_date": self.start_date,
                "initial_capital": self.initial_capital,
                "commission_rate": self.commission_rate,
                "min_commission": self.min_commission,
                "slippage_rate": self.slippage_rate,
                "lot_size": self.lot_size,
                "fill_price": self.fill_price,
                "signal_time": self.signal_time,
            }
        )


def validated_definition(row) -> dict:
    """The row's definition checked with the same validator the API uses on save.

    Rows can be edited directly in the database; execution and scheduling must not trust them.
    """
    from app.crud.exceptions import ValidationError
    from app.crud.strategy import FIELDS, check_definition

    try:
        return check_definition({name: getattr(row, name) for name in FIELDS})
    except ValidationError as exc:
        raise StrategyRunError(f"策略定义无效: {exc}") from exc


# --------------------------------------------------------------------------- pool


def _check_identity(members: list[UniverseMember]) -> list[UniverseMember]:
    seen: dict[str, list[UniverseMember]] = {}
    for m in members:
        seen.setdefault(m.code, []).append(m)
    duplicates = {code: ms for code, ms in seen.items() if len(ms) > 1}
    if duplicates:
        listed = "; ".join(f"{code} ({', '.join(m.type or '?' for m in ms)})" for code, ms in duplicates.items())
        raise StrategyRunError(f"标的池中代码重复: {listed}; 请保留一个")
    if not members:
        raise StrategyRunError("标的池为空")
    return members


async def resolve_pool(db: AsyncSession, spec: StrategySpec) -> list[UniverseMember]:
    """The strategy's pool: the preset's default pool, or a strategy pool's current members, in
    their order."""
    if spec.pool_kind == "preset":
        entries = get_preset(spec.preset).pool
        if not entries:
            raise StrategyRunError(f"预设 {spec.preset} 没有默认标的池: 请选择标的池")
        return await _resolve_entries(db, [(e.type, e.code) for e in entries], {e.code: e.label for e in entries})
    if spec.pool_id is None or await db.get(StrategyPool, spec.pool_id) is None:
        raise StrategyRunError("标的池已删除: 请重新选择标的池")
    return await _resolve_entries(db, await pool_members(db, spec.pool_id), {})


async def preset_pool_members(db: AsyncSession, preset_key: str, *, user_id: int | None = None) -> list[UniverseMember]:
    """A preset's default pool resolved like a run would (catalog names, else the preset label).

    ``user_id`` names the members from that user's catalog only (else the preset label, else the
    quote chain), so a name shown to them is never another user's note; the editor treats these
    names as the user's own. Without it the whole catalog is read, as a run does.
    """
    entries = get_preset(preset_key).pool
    pool_codes = [(e.type, e.code) for e in entries]
    labels = {e.code: e.label for e in entries}
    if user_id is None:
        return await _resolve_entries(db, pool_codes, labels)
    members = await _catalog_members(db, pool_codes, labels, user_id=user_id)
    return await _fill_missing_names(db, _check_identity(members))


async def preset_pools_members(
    db: AsyncSession, preset_keys: list[str], *, user_id: int
) -> dict[str, list[UniverseMember]]:
    """:func:`preset_pool_members` for several presets (``/strategies/meta``), with one catalog
    query for all of them; each pool is then checked and named exactly as there."""
    pools = {}
    for key in preset_keys:
        entries = get_preset(key).pool
        pools[key] = ([(e.type, e.code) for e in entries], {e.code: e.label for e in entries})
    codes = list(dict.fromkeys(c for pool_codes, _ in pools.values() for _, c in pool_codes))
    found = await _catalog_rows(db, codes, user_id=user_id)
    out = {}
    for key, (pool_codes, labels) in pools.items():
        members = _named_members(found, pool_codes, labels)
        out[key] = await _fill_missing_names(db, _check_identity(members))
    return out


async def _resolve_entries(
    db: AsyncSession, pool_codes: list[tuple[str, str]], labels: Mapping[str, str]
) -> list[UniverseMember]:
    """``(type, code)`` entries in their order. A code missing from the catalog is kept — named by
    ``labels`` (preset pools) and routed from its type and code — so it is still fetched (D19)."""
    return await _fill_missing_names(db, _check_identity(await _catalog_members(db, pool_codes, labels)))


async def _catalog_members(
    db: AsyncSession,
    pool_codes: list[tuple[str, str]],
    labels: Mapping[str, str],
    *,
    user_id: int | None = None,
) -> list[UniverseMember]:
    """``(type, code)`` entries as members named from the catalog, else ``labels``; read-only.

    ``user_id`` limits the catalog to that user's instruments (their names may be their own notes).
    A run passes none: strategies are global and read the whole catalog, as they always have.
    """
    found = await _catalog_rows(db, [c for _, c in pool_codes], user_id=user_id)
    return _named_members(found, pool_codes, labels)


async def _catalog_rows(
    db: AsyncSession, codes: list[str], *, user_id: int | None = None
) -> dict[tuple[str, str], tuple[str, str | None]]:
    """``(type, code)`` → ``(name, stored market)`` of the catalog rows for ``codes``."""
    stmt = select(Instrument.type, Instrument.code, Instrument.name, Instrument.market).where(
        Instrument.code.in_(codes)
    )
    if user_id is not None:
        stmt = stmt.where(Instrument.user_id == user_id)
    rows = (await db.execute(stmt)).all()
    return {(str(t), str(c)): (str(n or ""), m) for t, c, n, m in rows}


def _named_members(
    found: Mapping[tuple[str, str], tuple[str, str | None]],
    pool_codes: list[tuple[str, str]],
    labels: Mapping[str, str],
) -> list[UniverseMember]:
    members = []
    for type_value, code in pool_codes:
        name, stored = found.get((type_value, code), ("", None))
        members.append(UniverseMember(type_value, code, name or labels.get(code, ""), market_for(type_value, code, stored)))
    return members


#: Quote-chain routing by pool-entry type — the market hint to pass (the same
#: domains the frontend quotes with, so fund codes resolve through cn_etf) and
#: the backend to pin. Free hk/us quotes only come from tencent (tickflow
#: serves nothing for those domains on quote); futures and sector boards have
#: no free quote name, so those entries are never fetched.
_NAME_QUOTE_ROUTES = {
    "etf": ("cn_etf", None),
    "cn_stock": ("cn_stock", None),
    "hk_stock": ("hk_stock", "tencent"),
    "us_stock": ("us_stock", "tencent"),
}


def _fetch_missing_names(unnamed: list[UniverseMember]) -> dict[str, str]:
    """code → display name off the market-data chain for catalogue-missing members.

    One ``get_quote`` batch per routing group; the frame is indexed by the
    requested code and carries ``name`` (tickflow's ``ext.name``, tencent's
    own). Unresolvable codes come back absent. Raises freely — the caller
    owns the failure policy.
    """
    return _quote_names(unnamed)[0]


def _quote_names(unnamed: list[UniverseMember]) -> tuple[dict[str, str], set[str]]:
    """:func:`_fetch_missing_names`'s names, plus the codes whose quote batch failed: raised, or
    answered for none of its codes (as opposed to answering for others but not this one)."""
    groups: dict[tuple[str, str | None], list[str]] = {}
    for member in unnamed:
        route = _NAME_QUOTE_ROUTES.get(member.type)
        if route is not None:
            groups.setdefault(route, []).append(member.code)
    names: dict[str, str] = {}
    failed: set[str] = set()
    for (market, source), codes in groups.items():
        try:
            batch = fetch_quote(codes, market=market, source=source)
        except Exception:  # noqa: BLE001 - one name batch failing must not sink the others
            logger.debug("strategy.pool_name_quote_failed", market=market, source=source, codes=codes)
            failed.update(codes)
            continue
        # core_data's batch quote swallows backend errors (a warning each) and returns an empty
        # frame, indistinguishable from "none of these exist". With no strict mode to ask for, a
        # frame without a single requested code counts as a failure (ask again later); only a code
        # missing from a frame that answered for others is genuinely not found.
        if not isinstance(batch, pd.DataFrame) or not any(code in batch.index for code in codes):
            failed.update(codes)
            continue
        for code in codes:
            if code not in batch.index:
                continue
            name = batch.loc[code].get("name")
            if isinstance(name, str) and name.strip():
                names[code] = name.strip()
    return names, failed


async def _fill_missing_names(db: AsyncSession, members: list[UniverseMember]) -> list[UniverseMember]:
    """Name the members the catalogue left unnamed, best-effort.

    A quote batch per routing group fetches the name straight off the
    market-data chain; catalogue rows whose name was empty get it written
    back so the next run skips the lookup. Codes absent from the catalog
    keep their fetched name for this run only — the pool never inserts
    catalog rows. Every failure path (unconfigured backend, rate limit,
    commit) leaves the run untouched: this runs inside the scheduler's
    recorded-error boundary, so nothing here may raise.
    """
    if not any(not m.name for m in members):
        return members
    try:
        names = await asyncio.to_thread(_fetch_missing_names, [m for m in members if not m.name])
        if not names:
            return members
        filled = [m if m.name or m.code not in names else m._replace(name=names[m.code]) for m in members]
        for code, name in names.items():
            await db.execute(
                update(Instrument)
                .where(Instrument.code == code, Instrument.name.is_(None) | (Instrument.name == ""))
                .values(name=name)
            )
        await db.commit()
        return filled
    except Exception:
        logger.debug("strategy.pool_name_backfill_failed", exc_info=True)
        return members


# --------------------------------------------------------------------------- editor name lookup

#: Bounds for :func:`pool_entry_names`, which serves the strategy editor from the web process: at
#: most this many entries per call, codes up to this length, the quote fallback abandoned after this
#: many seconds, and at most this many quote lookups in flight process-wide (each holds a
#: default-executor thread).
POOL_NAMES_MAX_ENTRIES = 200
POOL_NAMES_MAX_CODE = 32
POOL_NAMES_QUOTE_TIMEOUT = 5.0
_POOL_NAME_QUOTE_SLOTS = threading.BoundedSemaphore(2)

#: Per-entry outcome of :func:`pool_entry_names`. ``unavailable``: a quote was needed but the
#: lookup was busy, timed out or failed -- worth asking again later, unlike ``not_found``.
PoolNameStatus = Literal["ok", "not_found", "unavailable", "invalid"]


class _QuoteSlot:
    """One acquired quote slot, released exactly once by whichever side ends up owning it: the
    worker when the call ran, the caller when it could not even be submitted."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held = True

    def release(self) -> None:
        with self._lock:
            if not self._held:
                return
            self._held = False
        _POOL_NAME_QUOTE_SLOTS.release()


def _quote_names_in_slot(unnamed: list[UniverseMember], slot: _QuoteSlot) -> tuple[dict[str, str], set[str]]:
    try:
        return _quote_names(unnamed)
    finally:
        slot.release()


def _consume_outcome(future: asyncio.Future) -> None:
    """Retrieve an abandoned lookup's exception so it is not reported as never retrieved."""
    if not future.cancelled():
        future.exception()


async def _bounded_quote_names(unnamed: list[UniverseMember]) -> tuple[dict[str, str], set[str]]:
    """``(names, unavailable codes)`` off the quote chain, off the event loop, bounded.

    The blocking quote call runs in the default executor. A slot is taken before submitting and
    released by the worker itself when the call really ends, so a call abandoned on timeout still
    counts against the cap until its thread finishes; a call that cannot be submitted gives its
    slot straight back. With every slot busy the lookup is skipped rather than queued. ``shield``
    keeps the timeout from cancelling a still-queued call, which would otherwise never run and
    never release its slot. Every code without an answer for those reasons is ``unavailable``.
    """
    every = {m.code for m in unnamed}
    if not _POOL_NAME_QUOTE_SLOTS.acquire(blocking=False):
        logger.info("strategy.pool_names_quote_busy", codes=len(unnamed))
        return {}, every
    slot = _QuoteSlot()
    try:
        future = asyncio.get_running_loop().run_in_executor(None, _quote_names_in_slot, unnamed, slot)
    except Exception:
        slot.release()
        logger.warning("strategy.pool_names_quote_submit_failed", exc_info=True)
        return {}, every
    future.add_done_callback(_consume_outcome)
    try:
        return await asyncio.wait_for(asyncio.shield(future), POOL_NAMES_QUOTE_TIMEOUT)
    except TimeoutError:
        logger.info("strategy.pool_names_quote_timeout", codes=len(unnamed))
    except Exception:
        logger.debug("strategy.pool_names_quote_failed", exc_info=True)
    return {}, every


def _preset_labels() -> dict[str, str]:
    """code → label over every preset's default pool."""
    return {e.code: e.label for preset in PRESETS.values() for e in preset.pool if e.label}


async def pool_entry_names(
    db: AsyncSession, entries: list[tuple[str, str]], *, user_id: int
) -> list[tuple[str, str, str | None, PoolNameStatus]]:
    """``(type, code, name, status)`` per entry, in order (see :data:`PoolNameStatus`).

    For the editor, display only: the caller's own catalog name, else a preset label, else the
    quote chain (bounded, see :func:`_bounded_quote_names`). A blank or over-long code is
    ``invalid`` on its own rather than failing the batch. Unlike a run (:func:`_fill_missing_names`)
    it reads only the caller's catalog, never writes it, and never raises over a name.
    """
    cleaned = [(t, c.strip()) for t, c in entries]
    valid = [(t, c) for t, c in cleaned if c and len(c) <= POOL_NAMES_MAX_CODE]
    members = await _catalog_members(db, valid, _preset_labels(), user_id=user_id)
    named = {(m.type, m.code): m.name for m in members}
    unnamed: dict[str, UniverseMember] = {}
    for m in members:
        if not m.name and m.type in _NAME_QUOTE_ROUTES:
            unnamed.setdefault(m.code, m)
    fetched, unavailable = await _bounded_quote_names(list(unnamed.values())) if unnamed else ({}, set())
    out: list[tuple[str, str, str | None, PoolNameStatus]] = []
    for (type_value, raw), (_, code) in zip(entries, cleaned, strict=True):
        if not code or len(code) > POOL_NAMES_MAX_CODE:
            out.append((type_value, raw, None, "invalid"))
            continue
        name = named.get((type_value, code)) or fetched.get(code)
        if name:
            out.append((type_value, code, name, "ok"))
        elif code in unavailable and code not in fetched:
            out.append((type_value, code, None, "unavailable"))
        else:
            out.append((type_value, code, None, "not_found"))
    return out


# --------------------------------------------------------------------------- market data


class MarketData(Protocol):
    """Synchronous fetch interface (runs in a worker thread)."""

    def daily(self, codes: list[str], min_bars: int, markets: Mapping[str, str]) -> tuple[dict, list[str]]: ...

    def minutes(self, codes: list[str], start: datetime, markets: Mapping[str, str]) -> tuple[dict, list[str]]: ...


class ProviderMarketData:
    """The real provider: tickflow first (tdx fallback), forward-adjusted, routed, rate limited,
    and strict about the shared rate limiter (an unavailable budget raises)."""

    def __init__(self, provider=None) -> None:
        if provider is None:
            from app.services.screening.provider import MarketDataProvider

            provider = MarketDataProvider(strict_rate_limit=True)
        self._provider = provider

    def daily(self, codes, min_bars, markets):
        from core_data import Frequency

        return self._provider.fetch(codes, min_bars, Frequency.DAILY.value, markets=dict(markets) or None)

    def minutes(self, codes, start, markets):
        from core_data import Frequency

        return self._provider.fetch_since(codes, start, Frequency.MINUTE_1.value, markets=dict(markets) or None)


# --------------------------------------------------------------------------- evaluation


@dataclass
class TodayInfo:
    date: date
    boundary: str
    bars: dict[str, dict]
    stale: dict[str, str | None] = field(default_factory=dict)
    suspended: list[str] = field(default_factory=list)
    rereads: int = 0


# --------------------------------------------------------------------------- stored book (D18)


def _num_or_none(value) -> float | None:
    if value is None:
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _order_to_json(o: Order) -> dict:
    # Bar numbers are positions in one run's panel; across runs they mean nothing, so a stored order
    # is "before this panel" (-1) and is identified by its dates and id.
    return {
        "order_id": o.order_id, "submitted_bar": -1, "submitted_on": o.submitted_on.date().isoformat(),
        "code": o.code, "value": o.value, "kind": o.kind, "side": o.side,
        "requested_shares": _num_or_none(o.requested_shares), "filled_shares": o.filled_shares, "status": o.status,
        "attempted_bar": None if o.attempted_bar is None else -1,
        "attempted_on": o.attempted_on.date().isoformat() if o.attempted_on is not None else None,
        "reasons": list(o.reasons),
    }


def _order_from_json(d: Mapping) -> Order:
    return Order(
        order_id=int(d["order_id"]), submitted_bar=int(d["submitted_bar"]), submitted_on=pd.Timestamp(d["submitted_on"]),
        code=str(d["code"]), value=float(d["value"]), kind=str(d["kind"]), side=d["side"],
        requested_shares=float("nan") if d["requested_shares"] is None else float(d["requested_shares"]),
        filled_shares=float(d["filled_shares"]), status=str(d["status"]), attempted_bar=d["attempted_bar"],
        attempted_on=pd.Timestamp(d["attempted_on"]) if d["attempted_on"] else None, reasons=list(d["reasons"]),
    )


def _decision_to_json(dec: Decision | None) -> dict | None:
    if dec is None:
        return None
    return {"members": list(dec.members), "weights": dict(dec.weights), "protected": sorted(dec.protected),
            "ranks": dict(dec.ranks), "ages": dict(dec.ages)}


def _decision_from_json(d: Mapping | None) -> Decision | None:
    if d is None:
        return None
    return Decision(tuple(d["members"]), {k: float(v) for k, v in d["weights"].items()}, frozenset(d["protected"]),
                    {k: int(v) for k, v in d["ranks"].items()}, {k: int(v) for k, v in d["ages"].items()})


#: A code's 前复权 reference: an official date and its official close, in the scale of the stored book.
Ref = tuple[date, float]


def _carry_json(carry) -> dict | None:
    if carry is None:
        return None
    return {f: {c: _num_or_none(v) for c, v in values.items()} for f, values in carry.items()}


def book_to_json(book: BookState, *, members: list[UniverseMember], refs: Mapping[str, Ref | None]) -> dict:
    """The JSON stored in ``strategy_days.state`` (floats round-trip exactly; NaN becomes null)."""
    return {
        "version": 1,
        "date": book.date.date().isoformat(),
        "codes": list(book.codes),
        "members": [m._asdict() for m in members],
        "cash": book.cash,
        "qty": dict(book.qty),
        "cost_basis": dict(book.cost_basis),
        "pending": [_order_to_json(o) for o in book.pending],
        "next_order_id": book.next_order_id,
        "next_trade_id": book.next_trade_id,
        "since": dict(book.since),
        "counter": book.counter,
        "previous": _decision_to_json(book.previous),
        "prev_nav": book.prev_nav,
        "carry": {f: {c: _num_or_none(v) for c, v in values.items()} for f, values in book.carry.items()},
        "origin": pd.Timestamp(book.origin).date().isoformat(),
        "window_date": pd.Timestamp(book.window_date).date().isoformat() if book.window_date is not None else None,
        "window_carry": _carry_json(book.window_carry),
        # Per code: the latest official date and close known for it (carried over days it had no bar).
        "refs": {c: ({"date": r[0].isoformat(), "close": r[1]} if r else None) for c, r in refs.items()},
    }


@dataclass(frozen=True)
class StoredBook:
    """The latest stored day of a strategy, as the runtime resumes from it."""

    date: date
    key: str
    book: BookState
    members: Mapping[str, UniverseMember]
    refs: Mapping[str, Ref]
    view: Mapping
    #: The ``strategy_days`` row id (the commit guard checks the latest row is still this one).
    row_id: int | None = None


def stored_book(row) -> StoredBook:
    """From a ``StrategyDay`` row (or anything with ``date``, ``book_key``, ``state``, ``view``)."""
    st = row.state
    if not isinstance(st, Mapping) or not st or "date" not in st:
        day_label = getattr(row, "date", None)
        raise StrategyRunError(
            f"已保存的策略状态不完整或已被裁剪 (date={day_label}): 请重置或重新回放策略"
        )
    book = BookState(
        date=pd.Timestamp(st["date"]),
        codes=tuple(st["codes"]),
        cash=float(st["cash"]),
        qty={c: float(v) for c, v in st["qty"].items()},
        cost_basis={c: float(v) for c, v in st["cost_basis"].items()},
        pending=tuple(_order_from_json(o) for o in st["pending"]),
        next_order_id=int(st["next_order_id"]),
        next_trade_id=int(st["next_trade_id"]),
        since={c: int(v) for c, v in st["since"].items()},
        counter=int(st["counter"]),
        previous=_decision_from_json(st["previous"]),
        prev_nav=float(st["prev_nav"]),
        carry={f: {c: v for c, v in values.items()} for f, values in st["carry"].items()},
        origin=pd.Timestamp(st["origin"]),
        window_date=pd.Timestamp(st["window_date"]) if st.get("window_date") else None,
        window_carry=st.get("window_carry"),
    )
    members = {m["code"]: UniverseMember(m["type"], m["code"], m["name"], m.get("market")) for m in st["members"]}
    return StoredBook(
        date=date.fromisoformat(st["date"]),
        key=row.book_key,
        book=book,
        members=members,
        refs=_refs_from_state(st),
        view=row.view,
        row_id=getattr(row, "id", None),
    )


def _refs_from_state(st: Mapping) -> dict[str, Ref]:
    if "refs" in st:
        return {c: (date.fromisoformat(r["date"]), float(r["close"])) for c, r in st["refs"].items() if r}
    # First Round-5 rows: one reference date for the whole pool.
    if not st.get("ref_date"):
        return {}
    day = date.fromisoformat(st["ref_date"])
    return {c: (day, float(v)) for c, v in (st.get("ref_close") or {}).items() if v is not None}


def _official_close(frames: Mapping[str, pd.DataFrame], code: str, day: date) -> float | None:
    frame = frames.get(code)
    if frame is None or frame.empty:
        return None
    rows = frame[frame.index.normalize() == pd.Timestamp(day)]
    return _num_or_none(rows["close"].iloc[-1]) if len(rows) else None


def rescale_for_adjustment(
    stored: StoredBook, frames: Mapping[str, pd.DataFrame]
) -> tuple[BookState, list[dict], dict[str, Ref]]:
    """前复权 rescale (D18): per code, where the fetched official close at its reference date differs
    from the stored one, shares x old/new (cost basis kept) and its carried prices x new/old.

    Returns the book, the events and the references re-expressed in the fetched scale (so an
    adjustment is applied exactly once). A held code whose reference cannot be fetched fails the run.
    """
    book = stored.book
    refs = dict(stored.refs)
    qty = dict(book.qty)
    carries = [{f: dict(values) for f, values in book.carry.items()}]
    if book.window_carry:
        carries.append({f: dict(values) for f, values in book.window_carry.items()})
    events = []
    for code, (day, old) in stored.refs.items():
        new = _official_close(frames, code, day)
        if new is None:
            if qty.get(code):
                raise StrategyRunError(f"前复权参考价缺失: {code} 在 {day.isoformat()} 无日线, 无法核对持仓股数")
            continue
        refs[code] = (day, new)
        if old <= 0 or new <= 0 or abs(new / old - 1) <= 1e-9:
            continue
        factor = old / new
        if qty.get(code):
            qty[code] = qty[code] * factor
        for carry in carries:
            for values in carry.values():
                if values.get(code) is not None:
                    values[code] = values[code] * (new / old)
        events.append({"date": day.isoformat(), "code": code, "old": old, "new": new, "factor": factor})
    if not events:
        return book, [], refs
    window = carries[1] if book.window_carry else book.window_carry
    return replace(book, qty=qty, carry=carries[0], window_carry=window), events, refs


@dataclass
class Evaluation:
    spec: StrategySpec
    members: list[UniverseMember]
    trigger: str
    started_at: datetime
    status: str = "ok"
    reason: str | None = None
    as_of: date | None = None
    signal_basis: str | None = None
    late: bool = False
    finished_at: datetime | None = None
    today: TodayInfo | None = None
    late_start: list[str] = field(default_factory=list)
    result: ReplayResult | None = None
    #: bootstrap (full replay) / advance (resumed) / preview (stores nothing).
    kind: str = "bootstrap"
    #: How many leading ``result.days`` may be committed (the rest is today's preview).
    committed: int = 0
    #: Per committed day: the 前复权 reference per code (latest official date and close it had).
    refs: list[dict[str, Ref]] = field(default_factory=list)
    #: Removed group members still held or pending (priced, never ranked).
    extras: list[UniverseMember] = field(default_factory=list)
    #: 前复权 rescale events applied to the stored book before advancing.
    adjustments: list[dict] = field(default_factory=list)
    #: Stored days were computed under another definition: delete them (and bootstrap).
    reset: bool = False
    book_key: str = ""
    #: The latest stored day's view, presented when nothing new was computed.
    stored_view: Mapping | None = None


def effective_boundary(cutoff: time, now: datetime) -> time | None:
    """min(cutoff, now floored to the minute) on the session grid; None before the open."""
    b = min(cutoff, now.time().replace(second=0, microsecond=0))
    if b < _OPEN:
        return None
    if _LUNCH_START < b < _LUNCH_END:
        return _LUNCH_START
    return min(b, _CLOSE)


def _bars_needed(start: date, today: date, history: int) -> int:
    return int(np.busday_count(start, today)) + 1 + history + 10


def _fetch_daily(data: MarketData, codes: list[str], min_bars: int, markets: Mapping[str, str]) -> dict:
    frames, skipped = data.daily(codes, min_bars, markets)
    frames = dict(frames)
    if skipped:
        more, still = data.daily(list(skipped), min_bars, {c: m for c, m in markets.items() if c in skipped})
        frames.update(more)
        if still:
            raise StrategyRunError(f"无日线数据: {', '.join(still)}")
    missing = [c for c in codes if c not in frames or frames[c] is None or frames[c].empty]
    if missing:
        raise StrategyRunError(f"无日线数据: {', '.join(missing)}")
    return frames


def _before(frames: dict[str, pd.DataFrame], day: date) -> dict[str, pd.DataFrame]:
    out = {code: frame[frame.index.normalize() < pd.Timestamp(day)] for code, frame in frames.items()}
    empty = [code for code, frame in out.items() if frame.empty]
    if empty:
        raise StrategyRunError(f"无日线数据: {', '.join(empty)}")
    return out


def _today_rows(frame: pd.DataFrame | None, today: date) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame()
    return frame[frame.index.normalize() == pd.Timestamp(today)]


def _today_bars(
    data: MarketData,
    codes: list[str],
    markets: Mapping[str, str],
    today: date,
    boundary: time,
    *,
    sleep: Callable[[float], None],
    rereads: int,
    delay: float,
) -> tuple[dict[str, pd.DataFrame], TodayInfo]:
    start = datetime.combine(today, time(0, 0))
    frames, _ = data.minutes(codes, start, markets)
    minutes = {c: _today_rows(frames.get(c), today) for c in codes}

    def lagging() -> list[str]:
        out = []
        for c, frame in minutes.items():
            if frame.empty:
                continue
            bar = synthesize_today(frame, boundary)
            label = None if bar is None else bar["last_label"]
            if label is None or label < boundary.strftime("%H:%M"):
                out.append(c)
        return out

    behind = lagging()
    used = 0
    while behind and used < rereads:
        sleep(delay)
        used += 1
        more, _ = data.minutes(behind, start, {c: m for c, m in markets.items() if c in behind})
        for c in behind:
            fresh = _today_rows(more.get(c), today)
            if not fresh.empty:
                minutes[c] = fresh
        behind = lagging()
    info = TodayInfo(date=today, boundary=boundary.strftime("%H:%M"), bars={}, rereads=used)
    for c in codes:
        frame = minutes[c]
        bar = synthesize_today(frame, boundary) if not frame.empty else None
        if bar is None or bar["last_label"] is None:
            info.suspended.append(c)
            continue
        info.bars[c] = bar
        if c in behind:
            info.stale[c] = bar["last_label"]
    return minutes, info


def evaluate(
    spec: StrategySpec,
    members: list[UniverseMember],
    data: MarketData,
    *,
    trigger: str,
    now: datetime | None = None,
    clock: Callable[[], datetime] = market_now,
    sleep: Callable[[float], None] = _time.sleep,
    rereads: int = MINUTE_REREADS,
    reread_delay: float = MINUTE_REREAD_DELAY,
    stored: StoredBook | None = None,
) -> Evaluation:
    """Evaluate one strategy now (synchronous; run it in a worker thread).

    Without a usable ``stored`` book this bootstraps (a full replay from the start date);
    otherwise it advances the stored book over the new days only. ``ev.committed`` says how many
    of ``ev.result.days`` may be stored (D18 commit rule): close mode drops today's row before
    15:00; in cutoff mode today is committable only at the cutoff itself (an earlier run's today is
    a preview).

    Today's eligibility is separate from catch-up: when today is not a trading day for this run
    (weekend, no daily bar yet in close mode, no minute bars in cutoff mode), settled past days are
    still advanced and committed; a *scheduled* run that commits nothing new is ``skipped``. Raises
    :class:`StrategyError` (incl. :class:`StrategyRunError`) when the strategy cannot be evaluated,
    and ``RateLimitUnavailable`` when the shared request budget cannot be reached.
    """
    now = now or clock()
    today = now.date()
    ev = Evaluation(spec=spec, members=list(members), trigger=trigger, started_at=now)
    ev.book_key = spec.book_key
    preset = get_preset(spec.preset)
    scheduled = trigger == "schedule"

    def skipped(reason: str) -> Evaluation:
        ev.status, ev.reason, ev.result = "skipped", reason, None
        ev.committed, ev.refs = 0, []
        ev.finished_at = clock()
        return ev

    if stored is not None and stored.key != ev.book_key:
        ev.reset, stored = True, None
    weekend = today.weekday() >= 5
    if stored is not None:
        # Removed group members still held or with a pending order stay in the pool, unranked.
        current = {m.code for m in members}
        pending = {o.code for o in stored.book.pending}
        keep = [c for c in stored.book.codes if c not in current and (stored.book.qty.get(c) or c in pending)]
        ev.extras = [stored.members.get(c) or UniverseMember("", c, "", None) for c in keep]
        ev.members = list(members) + ev.extras
        ev.kind = "advance"
        last_weekday = today - pd.offsets.BDay(1) if weekend else None
        if stored.date >= today or (weekend and scheduled and stored.date >= last_weekday.date()):
            if scheduled and stored.date < today:
                return skipped("周末非交易日")
            # Nothing can be new: a day is never re-applied.
            ev.kind, ev.stored_view = "preview", stored.view
            ev.as_of, ev.signal_basis = stored.date, stored.view.get("signal_basis")
            ev.finished_at = clock()
            return ev
    codes = [m.code for m in ev.members]
    markets = {m.code: m.market for m in ev.members if m.market}
    min_bars = _bars_needed(spec.start_date, today, preset.history) if stored is None else _advance_bars(stored, today, preset.history)

    today_bars: TodayBars | None = None
    final_today = True
    not_today: str | None = "周末非交易日" if weekend else None
    if spec.cutoff is None:
        frames = _fetch_daily(data, codes, min_bars, markets)
        if not weekend and not any(len(_today_rows(f, today)) for f in frames.values()):
            not_today = "今日无日线(非交易日或尚未发布)"
        if now.time() < _CLOSE or not_today:
            # Before the close today's official row (if any) is partial: never computed or stored.
            frames = _before(frames, today)
        ev.signal_basis = "close"
    else:
        cutoff = time(*map(int, spec.cutoff.split(":")))
        boundary = effective_boundary(cutoff, now) if not weekend else None
        info = None
        if boundary is not None:
            _, info = _today_bars(data, codes, markets, today, boundary, sleep=sleep, rereads=rereads,
                                  delay=reread_delay)
            if not info.bars:
                info = None
        if info is None and not weekend:
            not_today = "今日无分钟数据(非交易日)"
        frames = _fetch_daily(data, codes, min_bars, markets)
        if info is not None:
            ev.today = info
            today_bars = TodayBars(pd.Timestamp(today), {c: b for c, b in info.bars.items()})
            final_today = info.boundary == spec.cutoff
            ev.signal_basis = ("cutoff " if final_today else "partial ") + info.boundary
        else:
            # No bar for today can be synthesized (before the open, a weekend, or no minutes):
            # only settled past days, on their official closes. A daily row dated today must not be
            # used — it may be a partial intraday bar, or a close beyond the cutoff.
            frames = _before(frames, today)
            ev.signal_basis = "close"

    refs: dict[str, Ref] = {}
    if stored is None:
        result = replay(preset, frames, codes, start_date=spec.start_date, capital=spec.initial_capital,
                        costs=spec.costs, timing=spec.timing, today=today_bars)
        trim_start = result.panel.index[0]
        ev.late_start = [c for c, first in result.panel.first_dates.items() if first is None or first > trim_start]
    else:
        book, ev.adjustments, refs = rescale_for_adjustment(stored, frames)
        result = advance(preset, frames, codes, book, capital=spec.initial_capital, costs=spec.costs,
                         timing=spec.timing, today=today_bars, excluded={m.code for m in ev.extras})
    ev.result = result
    days = result.days
    preview_today = bool(days) and today_bars is not None and not final_today and days[-1].date.date() == today
    ev.committed = len(days) - (1 if preview_today else 0)
    official = _official_dates(frames)
    for d in days[: ev.committed]:
        day = d.date.date()
        refs = _references(frames, official, codes, day, refs, synthesized=today_bars is not None and day == today)
        ev.refs.append(dict(refs))
    if not_today and scheduled and ev.committed == 0:
        return skipped(not_today)
    if not days:
        ev.kind, ev.stored_view = "preview", stored.view if stored is not None else None
        ev.as_of = stored.date if stored is not None else None
        ev.signal_basis = stored.view.get("signal_basis") if stored is not None else ev.signal_basis
    else:
        ev.as_of = days[-1].date.date()
        if ev.committed == 0:
            ev.kind = "preview"
    ev.finished_at = clock()
    if spec.cutoff is not None and ev.today is not None:
        ev.late = ev.finished_at.date() == today and ev.finished_at.time() >= _CLOSE
    return ev


def _advance_bars(stored: StoredBook, today: date, history: int) -> int:
    """Bars an advance must fetch: back to the stored window start (or the origin) and to the oldest
    reference date of a held code (its 前复权 check), plus the new days."""
    book = stored.book
    if book.window_carry is None:
        earliest = stored.date - pd.offsets.BDay(2 * history)
        earliest = earliest.date()
    else:
        earliest = (pd.Timestamp(book.window_date) if book.window_date is not None else pd.Timestamp(book.origin)).date()
    held_refs = [d for c, (d, _) in stored.refs.items() if book.qty.get(c)]
    earliest = min([earliest, *held_refs])
    return int(np.busday_count(earliest, today)) + 1 + 12


def _official_dates(frames: Mapping[str, pd.DataFrame]) -> dict[str, pd.DatetimeIndex]:
    """Per code, the normalized dates with a finite official close (sorted)."""
    out = {}
    for code, frame in frames.items():
        if frame is None or frame.empty:
            out[code] = pd.DatetimeIndex([])
            continue
        valid = frame[np.isfinite(frame["close"].to_numpy(dtype=float))]
        out[code] = pd.DatetimeIndex(valid.index.normalize()).unique().sort_values()
    return out


def _references(frames, official, codes, day: date, previous: Mapping[str, Ref], *, synthesized: bool) -> dict[str, Ref]:
    """Per code, the 前复权 reference after a committed day: its latest official close on or before the
    day (before it for a live, synthesized day); a code without a newer bar keeps its previous one."""
    out = dict(previous)
    bound = pd.Timestamp(day)
    for code in codes:
        dates = official.get(code)
        if dates is None or not len(dates):
            continue
        pos = int(dates.searchsorted(bound, side="left" if synthesized else "right")) - 1
        if pos < 0:
            continue
        ref_day = dates[pos].date()
        if code in out and out[code][0] >= ref_day:
            continue
        close = _official_close(frames, code, ref_day)
        if close is not None:
            out[code] = (ref_day, close)
    return out
