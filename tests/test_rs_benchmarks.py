"""Tests for the rs_benchmarks / relative_strength_map models and seeding."""

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.models.relative_strength_map import RelativeStrengthMap
from app.models.rs_benchmark import RsBenchmark
from app.services.rs_benchmarks import DEFAULT_BENCHMARKS, seed_rs_benchmarks


@pytest.fixture(autouse=True)
async def _setup():
    from app.core.database import async_session, init_db

    await init_db()
    async with async_session() as db:
        await db.execute(delete(RelativeStrengthMap))
        await db.execute(delete(RsBenchmark))
        await db.commit()


async def test_seed_creates_the_five_families():
    from app.core.database import async_session

    async with async_session() as db:
        added = await seed_rs_benchmarks(db)
    assert added == len(DEFAULT_BENCHMARKS) == 21
    async with async_session() as db:
        rows = (await db.execute(select(RsBenchmark))).scalars().all()
    assert len(rows) == 21
    by_code = {r.code: r for r in rows}
    assert by_code["000300"].name == "沪深300"
    assert by_code["932000"].name == "中证2000"
    assert by_code["399102"].name == "创业板综"
    # 上证50 joins the equity family (IH's parent index).
    assert by_code["000016"].name == "上证50"
    assert by_code["000016"].market == "cn_index"
    # The 南华 commodity family routes through the futures index domain.
    for code, name in (
        ("NHCI", "南华商品综合指数"),
        ("NHII", "南华工业品指数"),
        ("NHAI", "南华农产品指数"),
        ("NHMI", "南华金属指数"),
        ("NHEI", "南华能源指数"),
    ):
        assert by_code[code].name == name
        assert by_code[code].market == "cn_future_index"
    # The HK/US families route under the domains the free chain serves
    # those markets' index bars under.
    for code, name, market in (
        ("hkHSI", "恒生指数", "hk_stock"),
        ("hkHSTECH", "恒生科技指数", "hk_stock"),
        ("usINX", "标普500", "us_stock"),
        ("usIXIC", "纳斯达克综合", "us_stock"),
        ("usDJI", "道琼斯", "us_stock"),
    ):
        assert by_code[code].name == name
        assert by_code[code].market == market
    assert {r.market for r in rows} == {
        "cn_index", "cn_future_index", "hk_stock", "us_stock",
    }
    assert all(r.enabled for r in rows)
    assert [r.code for r in sorted(rows, key=lambda r: r.sort_order)] == [
        c for c, _n, _m, _s in sorted(DEFAULT_BENCHMARKS, key=lambda t: t[3])
    ]


async def test_seed_is_idempotent():
    from app.core.database import async_session

    async with async_session() as db:
        assert await seed_rs_benchmarks(db) == 21
    async with async_session() as db:
        assert await seed_rs_benchmarks(db) == 0
    async with async_session() as db:
        rows = (await db.execute(select(RsBenchmark))).scalars().all()
    assert len(rows) == 21


async def test_seed_never_overwrites_user_modifications():
    from app.core.database import async_session

    async with async_session() as db:
        await seed_rs_benchmarks(db)
    async with async_session() as db:
        row = (
            await db.execute(select(RsBenchmark).where(RsBenchmark.code == "000300"))
        ).scalar_one()
        row.enabled = False
        row.name = "我的沪深300"
        await db.commit()
    async with async_session() as db:
        assert await seed_rs_benchmarks(db) == 0
    async with async_session() as db:
        row = (
            await db.execute(select(RsBenchmark).where(RsBenchmark.code == "000300"))
        ).scalar_one()
    assert row.enabled is False
    assert row.name == "我的沪深300"


async def test_map_unique_constraint_rejects_duplicate_pair():
    from app.core.database import async_session

    async with async_session() as db:
        db.add(
            RelativeStrengthMap(type="cn_stock", code="600519", benchmark_code="000300")
        )
        await db.commit()
    async with async_session() as db:
        db.add(
            RelativeStrengthMap(
                type="cn_stock", code="600519", benchmark_code="000300", is_default=True
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()


async def test_partial_index_rejects_second_default_for_same_stock():
    from app.core.database import async_session

    async with async_session() as db:
        db.add(
            RelativeStrengthMap(
                type="cn_stock", code="600519", benchmark_code="000300", is_default=True
            )
        )
        db.add(
            RelativeStrengthMap(
                type="cn_stock", code="600519", benchmark_code="000905", is_default=True
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()


async def test_map_allows_same_code_across_benchmarks_with_one_default():
    from app.core.database import async_session

    async with async_session() as db:
        db.add_all(
            [
                RelativeStrengthMap(
                    type="cn_stock", code="600519", benchmark_code="000300", is_default=True
                ),
                RelativeStrengthMap(
                    type="cn_stock", code="600519", benchmark_code="000905"
                ),
            ]
        )
        await db.commit()
    async with async_session() as db:
        rows = (await db.execute(select(RelativeStrengthMap))).scalars().all()
    assert len(rows) == 2
    assert sum(1 for r in rows if r.is_default) == 1


async def test_startup_lifespan_seeds_catalogue():
    """The lifespan wiring: entering the app context seeds an empty catalogue."""
    from app.core.database import async_session
    from app.main import app

    async with app.router.lifespan_context(app):
        pass

    async with async_session() as db:
        rows = (
            await db.execute(select(RsBenchmark).order_by(RsBenchmark.sort_order))
        ).scalars().all()
    assert [r.code for r in rows] == [
        c for c, _n, _m, _s in sorted(DEFAULT_BENCHMARKS, key=lambda t: t[3])
    ]
