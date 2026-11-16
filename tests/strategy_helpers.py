"""Shared helpers for the strategy persistence/runtime/scheduler/API tests (no network)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd

#: A Wednesday; tests pin the market clock to it.
TODAY = date(2026, 10, 14)
CODES = ("510300", "510500", "159915", "518880")


def daily_frames(codes=CODES, n: int = 140, end: date = TODAY, seed: int = 5, include_end: bool = True) -> dict:
    """Trending random-walk daily bars on business days ending at ``end``."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end=pd.Timestamp(end), periods=n)
    if not include_end:
        dates = dates[:-1]
    out = {}
    for i, code in enumerate(codes):
        drift = np.where((np.arange(len(dates)) // 30 + i) % 3 == 0, -0.002, 0.004)
        closes = (10 + 2 * i) * np.exp(np.cumsum(drift + rng.normal(0, 0.01, len(dates))))
        opens = closes * np.exp(rng.normal(0, 0.003, len(dates)))
        high = np.maximum(opens, closes) * 1.004
        low = np.minimum(opens, closes) * 0.996
        vol = np.full(len(dates), 1e6)
        out[code] = pd.DataFrame({"open": opens, "high": high, "low": low, "close": closes, "volume": vol,
                                  "amount": vol * closes}, index=dates)
    return out


def minute_labels(day: date, until: str = "15:00") -> list[datetime]:
    limit = time(*map(int, until.split(":")))
    labels = [datetime.combine(day, time(9, 30))]
    t = datetime.combine(day, time(9, 31))
    while t.time() <= time(11, 30):
        labels.append(t)
        t += timedelta(minutes=1)
    t = datetime.combine(day, time(13, 1))
    while t.time() <= time(15, 0):
        labels.append(t)
        t += timedelta(minutes=1)
    return [x for x in labels if x.time() <= limit]


def minute_frame(day: date, start_price: float, until: str = "15:00", drift: float = 0.0001) -> pd.DataFrame:
    labels = minute_labels(day, until)
    closes = start_price * np.exp(drift * np.arange(1, len(labels) + 1))
    return pd.DataFrame({"open": closes, "high": closes * 1.0005, "low": closes * 0.9995, "close": closes,
                         "volume": np.full(len(labels), 1000.0), "amount": closes * 1000.0},
                        index=pd.DatetimeIndex(labels))


class FakeMarketData:
    """Scripted daily and minute responses; records every request."""

    def __init__(self, daily: dict, minutes: list[dict] | dict | None = None, *, omit_first: tuple = (),
                 never: tuple = ()):
        self._daily = daily
        self._minutes = minutes if isinstance(minutes, list) else [minutes or {}]
        self._omit_first = set(omit_first)
        self._never = set(never)
        self.daily_calls: list[tuple[list[str], int, dict]] = []
        self.minute_calls: list[tuple[list[str], datetime, dict]] = []

    def daily(self, codes, min_bars, markets):
        self.daily_calls.append((list(codes), min_bars, dict(markets)))
        first = len(self.daily_calls) == 1
        data = {c: self._daily[c] for c in codes
                if c in self._daily and c not in self._never and not (first and c in self._omit_first)}
        return data, [c for c in codes if c not in data]

    def minutes(self, codes, start, markets):
        idx = min(len(self.minute_calls), len(self._minutes) - 1)
        self.minute_calls.append((list(codes), start, dict(markets)))
        payload = self._minutes[idx]
        data = {c: payload[c] for c in codes if c in payload}
        return data, [c for c in codes if c not in data]


def at(hour: int = 0, minute: int = 0, second: int = 0, day: date = TODAY) -> datetime:
    """A naive wall-clock moment (the market clock and stored stamps are naive)."""
    return datetime.combine(day, time(hour, minute, second))


def fixed_clock(*moments: datetime):
    """A clock returning the given moments in turn (the last one repeats)."""
    seq = list(moments)

    def clock():
        return seq.pop(0) if len(seq) > 1 else seq[0]

    return clock


async def reset_strategy_tables():
    from sqlalchemy import delete

    from app.core.database import async_session, init_db
    from app.models.instrument import Group, Instrument, InstrumentGroupLink
    from app.models.scheduled_job import Alert
    from app.models.strategy import Strategy, StrategyDay, StrategyPool, StrategyPoolMember, StrategyRun

    await init_db()
    async with async_session() as db:
        for model in (StrategyDay, StrategyRun, Strategy, StrategyPoolMember, StrategyPool, Alert,
                      InstrumentGroupLink, Group, Instrument):
            await db.execute(delete(model))
        await db.commit()
    DEFAULT_POOL["id"] = await make_pool(CODES, name="默认池")


#: The pool ``strategy_values`` runs on (all of ``CODES``), re-created by ``reset_strategy_tables``.
DEFAULT_POOL = {"id": 1}


async def make_pool(codes, *, name: str | None = None, type_: str = "etf") -> int:
    """A strategy pool of ``codes`` (``(type, code)`` pairs or bare codes of ``type_``), in order."""
    from app.core.database import async_session
    from app.models.strategy import StrategyPool, StrategyPoolMember

    entries = [c if isinstance(c, tuple) else (type_, c) for c in codes]
    async with async_session() as db:
        pool = StrategyPool(name=name or f"pool-{'-'.join(c for _, c in entries)}")
        db.add(pool)
        await db.flush()
        db.add_all(StrategyPoolMember(pool_id=pool.id, position=i, type=t, code=c) for i, (t, c) in enumerate(entries))
        await db.commit()
        return pool.id


async def ensure_user(username: str, password: str = "password123456"):
    from app.core.database import async_session
    from app.crud.user import create_user, get_user_by_username

    async with async_session() as db:
        user = await get_user_by_username(db, username)
        if user is None:
            user = await create_user(db, username, password)
        return user


def strategy_values(**overrides) -> dict:
    values = {
        "name": "S1",
        "preset": "dual_slope20_26",
        "pool_kind": "pool",
        "pool_id": DEFAULT_POOL["id"],
        "start_date": (pd.Timestamp(TODAY) - pd.offsets.BDay(40)).date(),
        "initial_capital": 100_000.0,
        "trigger_params": {"time": "15:30:00", "days": "weekdays"},
    }
    values.update(overrides)
    return values


async def insert_strategy(**overrides) -> int:
    from app.core.database import async_session
    from app.crud.strategy import check_definition
    from app.models.strategy import Strategy

    data = check_definition(strategy_values(**overrides))
    async with async_session() as db:
        row = Strategy(**data)
        db.add(row)
        await db.commit()
        return row.id
