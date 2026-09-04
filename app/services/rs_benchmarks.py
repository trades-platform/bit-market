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

#: The ten benchmark indices relative strength is measured against, in
#: display order. Codes are the exchange codes the ``cn_index`` market
#: resolves: Shanghai indices are ``000xxx``, Shenzhen ``399xxx``, and CSI
#: (中证指数公司) published ones like 中证2000 are ``932xxx``. Verified
#: fetchable under ``market="cn_index"``: the nine CN indices smoke-tested
#: 2026-08-30 (incl. 932000 中证2000), 北证50 on 2026-09-04 — so no
#: name-fallback is needed. 北证50 (899050)
#: lives in tickflow's separate CN_Index_BJ universe, which core-data
#: resolves since 236bb0e; tdx doesn't serve it and eastmoney is the only
#: free fallback.
DEFAULT_BENCHMARKS: tuple[tuple[str, str, int], ...] = (
    ("000300", "沪深300", 10),
    ("000905", "中证500", 20),
    ("000852", "中证1000", 30),
    ("932000", "中证2000", 40),
    ("000985", "中证全指", 50),
    ("000688", "科创50", 60),
    ("399673", "创业50", 70),
    ("000680", "科创综指", 80),
    ("399102", "创业板综", 90),
    ("899050", "北证50", 100),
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
        {"code": code, "name": name, "market": "cn_index", "sort_order": sort}
        for code, name, sort in DEFAULT_BENCHMARKS
        if code not in existing
    ]
    if missing:
        await db.execute(insert(RsBenchmark).values(missing))
        await db.commit()
    return len(missing)
