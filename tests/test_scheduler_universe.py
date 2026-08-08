"""Tests for the shared scheduled-job universe resolver."""

import pytest
from sqlalchemy import delete

from app.core.config import get_settings
from app.crud import group as group_crud
from app.crud import instrument as instrument_crud
from app.crud.user import create_user
from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType
from app.models.user import User
from app.services.scheduler.context import JobContext
from app.services.scheduler.universe import (
    UniverseMember,
    keep_pair,
    resolve_universe,
    run_per_instrument,
)


@pytest.fixture(autouse=True)
async def _setup():
    from app.core.database import async_session, init_db

    await init_db()
    async with async_session() as db:
        await db.execute(delete(InstrumentGroupLink))
        await db.execute(delete(Instrument))
        await db.execute(delete(User))
        await db.commit()


def _ctx(db) -> JobContext:
    return JobContext(db=db, kline=None, settings=get_settings())


async def _seed_user(db) -> int:
    user = await create_user(db, "universe_user", "pw12345678")
    return user.id


async def test_single_code_resolves_to_one_pair_with_looked_up_type():
    from app.core.database import async_session

    async with async_session() as db:
        uid = await _seed_user(db)
        await instrument_crud.create_instrument(db, uid, InstrumentType.ETF, "510300", "沪深300ETF")
        universe = await resolve_universe(_ctx(db), code="510300")
    assert universe == [UniverseMember("etf", "510300", "沪深300ETF")]


async def test_single_uncatalogued_code_still_resolves():
    from app.core.database import async_session

    async with async_session() as db:
        await _seed_user(db)
        universe = await resolve_universe(_ctx(db), code="999999")
    # Honoured as-is with an empty best-effort type and name; never filtered out.
    assert universe == [UniverseMember("", "999999", "")]


async def test_group_resolves_to_members():
    from app.core.database import async_session

    async with async_session() as db:
        uid = await _seed_user(db)
        a = await instrument_crud.create_instrument(db, uid, InstrumentType.CN_STOCK, "600000", "浦发")
        b = await instrument_crud.create_instrument(db, uid, InstrumentType.CN_STOCK, "600519", "茅台")
        await instrument_crud.create_instrument(db, uid, InstrumentType.CN_STOCK, "000001", "平安")
        group = await group_crud.create_group(db, uid, "观察池", InstrumentType.CN_STOCK)
        await group_crud.add_instrument_to_group(db, uid, group, a.id)
        await group_crud.add_instrument_to_group(db, uid, group, b.id)
        universe = await resolve_universe(_ctx(db), group_id=group.id)
    assert set(universe) == {
        UniverseMember("cn_stock", "600000", "浦发"),
        UniverseMember("cn_stock", "600519", "茅台"),
    }


async def test_scope_type_filters_by_type():
    from app.core.database import async_session

    async with async_session() as db:
        uid = await _seed_user(db)
        await instrument_crud.create_instrument(db, uid, InstrumentType.ETF, "510300", "沪深300ETF")
        await instrument_crud.create_instrument(db, uid, InstrumentType.CN_STOCK, "600000", "浦发")
        universe = await resolve_universe(_ctx(db), scope_type="etf")
    assert universe == [UniverseMember("etf", "510300", "沪深300ETF")]


async def test_explicit_codes_resolve_and_filter_st():
    from app.core.database import async_session

    async with async_session() as db:
        uid = await _seed_user(db)
        await instrument_crud.create_instrument(db, uid, InstrumentType.CN_STOCK, "600000", "浦发")
        universe = await resolve_universe(
            _ctx(db),
            codes=[{"type": "cn_stock", "code": "600000"}, {"type": "etf", "code": "510300"}],
        )
    # Names are filled in from the catalogue where known, left empty otherwise.
    assert set(universe) == {
        UniverseMember("cn_stock", "600000", "浦发"),
        UniverseMember("etf", "510300", ""),
    }


async def test_explicit_codes_do_not_borrow_a_name_from_another_type():
    """A code catalogued under one type must not name the same code under another."""
    from app.core.database import async_session

    async with async_session() as db:
        uid = await _seed_user(db)
        await instrument_crud.create_instrument(db, uid, InstrumentType.CN_STOCK, "AAPL", "某A股")
        universe = await resolve_universe(
            _ctx(db), codes=[{"type": "us_stock", "code": "AAPL"}]
        )
    # Same code, different type -> honoured as targeted, with no name attached.
    assert universe == [UniverseMember("us_stock", "AAPL", "")]


async def test_no_target_returns_whole_catalogue():
    from app.core.database import async_session

    async with async_session() as db:
        uid = await _seed_user(db)
        await instrument_crud.create_instrument(db, uid, InstrumentType.ETF, "510300", "沪深300ETF")
        await instrument_crud.create_instrument(db, uid, InstrumentType.CN_STOCK, "600000", "浦发")
        universe = await resolve_universe(_ctx(db))
    assert set(universe) == {
        UniverseMember("etf", "510300", "沪深300ETF"),
        UniverseMember("cn_stock", "600000", "浦发"),
    }


def test_keep_pair_excludes_st_and_non_index_futures():
    assert keep_pair("cn_stock", "600000", "浦发银行") is True
    assert keep_pair("cn_stock", "000005", "ST星源") is False
    assert keep_pair("futures", "IF8888") is True
    assert keep_pair("futures", "IF9999") is False


# --- run_per_instrument ----------------------------------------------------


async def test_run_per_instrument_aggregates_hits():
    universe = [
        UniverseMember("cn_stock", "600000", "浦发"),
        UniverseMember("cn_stock", "600519", "茅台"),
        UniverseMember("etf", "510300", "沪深300"),
    ]

    async def per_code(member):
        # Only the two cn_stock members "match".
        if member.type == "cn_stock":
            return {"code": member.code, "type": member.type, "name": member.name}
        return None

    payload = await run_per_instrument(universe, per_code)
    assert payload is not None
    assert payload["scanned"] == 3
    assert payload["matched_count"] == 2
    assert {h["code"] for h in payload["matched"]} == {"600000", "600519"}
    assert {h["name"] for h in payload["matched"]} == {"浦发", "茅台"}


async def test_run_per_instrument_returns_none_when_no_match():
    universe = [
        UniverseMember("etf", "510300", "沪深300"),
        UniverseMember("etf", "510500", "中证500"),
    ]

    async def per_code(member):
        return None

    assert await run_per_instrument(universe, per_code) is None
