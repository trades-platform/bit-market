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


async def test_seed_creates_the_ten_benchmarks():
    from app.core.database import async_session

    async with async_session() as db:
        added = await seed_rs_benchmarks(db)
    assert added == 10
    async with async_session() as db:
        rows = (await db.execute(select(RsBenchmark))).scalars().all()
    assert len(rows) == 10
    by_code = {r.code: r for r in rows}
    assert by_code["000300"].name == "沪深300"
    assert by_code["932000"].name == "中证2000"
    assert by_code["399102"].name == "创业板综"
    assert all(r.market == "cn_index" for r in rows)
    assert all(r.enabled for r in rows)
    assert [r.code for r in sorted(rows, key=lambda r: r.sort_order)] == [
        c for c, _n, _s in sorted(DEFAULT_BENCHMARKS, key=lambda t: t[2])
    ]


async def test_seed_is_idempotent():
    from app.core.database import async_session

    async with async_session() as db:
        assert await seed_rs_benchmarks(db) == 10
    async with async_session() as db:
        assert await seed_rs_benchmarks(db) == 0
    async with async_session() as db:
        rows = (await db.execute(select(RsBenchmark))).scalars().all()
    assert len(rows) == 10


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
        c for c, _n, _s in sorted(DEFAULT_BENCHMARKS, key=lambda t: t[2])
    ]
