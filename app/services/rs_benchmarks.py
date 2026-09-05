"""Seed data and seeding for the ``rs_benchmarks`` catalogue.

Seeding is **insert-missing-by-code only**: it never updates an existing row,
so operator edits (rename, disable, reorder) survive restarts, and running it
again is a no-op. Called once from the app startup lifespan, after
``init_db`` has created the table.
"""

from __future__ import annotations

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.rs_benchmark import RsBenchmark

#: The benchmark indices relative strength is measured against, in display
#: order, as ``(code, name, data market, sort)``. Five families by data
#: market: the equity/sector benchmarks resolve under ``cn_index`` —
#: Shanghai indices are ``000xxx``, Shenzhen ``399xxx``, CSI (中证指数公司)
#: published ones like 中证2000 are ``932xxx`` (verified fetchable
#: 2026-08-30/09-04), plus 上证50 as IH's parent; the 南华 commodity
#: benchmarks under ``cn_future_index`` (NH codes on the nanhua gateway,
#: names from its own contract metadata, read 2026-09-05 — NHCI is
#: 南华商品综合指数, NHEI is 南华能源指数, distinct from NHECI 南华能化指数);
#: and the HK/US benchmarks under ``hk_stock``/``us_stock`` — the domains
#: the free chain actually serves those markets' index bars under (tencent;
#: fetched with a pinned source, see the RS service). Codes are the tencent
#: quote codes (hkHSI…usDJI, verified 2026-09-05; hkHSCI/usRUT/usSOX are
#: not served). Family sort order pins each family's materialization
#: default: 沪深300, NHCI, 恒生指数, 标普500.
DEFAULT_BENCHMARKS: tuple[tuple[str, str, str, int], ...] = (
    ("000300", "沪深300", "cn_index", 10),
    ("000905", "中证500", "cn_index", 20),
    ("000852", "中证1000", "cn_index", 30),
    ("932000", "中证2000", "cn_index", 40),
    ("000985", "中证全指", "cn_index", 50),
    ("000688", "科创50", "cn_index", 60),
    ("399673", "创业50", "cn_index", 70),
    ("000680", "科创综指", "cn_index", 80),
    ("399102", "创业板综", "cn_index", 90),
    ("899050", "北证50", "cn_index", 100),
    ("000016", "上证50", "cn_index", 110),
    ("NHCI", "南华商品综合指数", "cn_future_index", 120),
    ("NHII", "南华工业品指数", "cn_future_index", 130),
    ("NHAI", "南华农产品指数", "cn_future_index", 140),
    ("NHMI", "南华金属指数", "cn_future_index", 150),
    ("NHEI", "南华能源指数", "cn_future_index", 160),
    ("hkHSI", "恒生指数", "hk_stock", 170),
    ("hkHSTECH", "恒生科技指数", "hk_stock", 180),
    ("usINX", "标普500", "us_stock", 190),
    ("usIXIC", "纳斯达克综合", "us_stock", 200),
    ("usDJI", "道琼斯", "us_stock", 210),
)


async def seed_rs_benchmarks(db: AsyncSession) -> int:
    """Insert catalogue rows for codes not yet present; return how many.

    Insert-only by design (see module docstring): an existing row is never
    overwritten, so user modifications survive restarts.
    """
    existing = {
        str(code)
        for (code,) in (await db.execute(select(RsBenchmark.code))).all()
    }
    missing = [
        {"code": code, "name": name, "market": market, "sort_order": sort}
        for code, name, market, sort in DEFAULT_BENCHMARKS
        if code not in existing
    ]
    if missing:
        await db.execute(insert(RsBenchmark).values(missing))
        await db.commit()
    return len(missing)
