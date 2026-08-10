"""Sync sector boards from tdx into ``sector`` instruments.

Fetches the board list for all six tdx board categories (行业/概念/策略/申万一级/
申万二级/申万三级) and upserts each board as a ``sector`` instrument, auto-
assigned to a group named after its category. Mirrors the hk-connect sync, but
reaches the tdx backend directly for numeric board codes — ``core_data``'s
``get_members`` returns names only, and 167 of 1056 names collide across
categories, so the numeric code is the unique key.
"""

from __future__ import annotations

import asyncio

import structlog
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud import group as group_crud
from app.crud import instrument as instrument_crud
from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType

logger = structlog.get_logger(__name__)

_TYPE = InstrumentType.SECTOR

#: Category label -> the backend market domain that serves those boards.
#:
#: The label is what the auto-created group is named, and a group's name is
#: operator-editable; the domain is what a fetch has to send. Keeping the pair
#: here means the sync can record the domain on each board while it still knows
#: which category it came from -- afterwards only the label survives, and only
#: for as long as nobody renames the group.
LABEL_TO_DOMAIN: dict[str, str] = {
    "行业": "cn_industry",
    "概念": "cn_concept",
    "策略": "cn_strategy",
    "申万一级": "cn_sw_l1",
    "申万二级": "cn_sw_l2",
    "申万三级": "cn_sw_l3",
}

#: tdx board_type → category label (used as the auto-group name).
_BOARD_CATEGORIES = {
    0: "行业",
    3: "概念",
    4: "策略",
    7: "申万一级",
    8: "申万二级",
    9: "申万三级",
}


class SectorSyncResult(BaseModel):
    created: int = 0  # instruments newly created this call
    linked: int = 0  # boards added to a category group this call
    total: int = 0  # boards fetched across all categories
    categories: dict[str, int] = {}  # {category: board count}


def _fetch_sector_boards() -> dict[str, list[tuple[str, str]]]:
    """Fetch boards from tdx for every category → ``{label: [(code, name), ...]}``.

    Runs off the event loop. Reaches the tdx backend directly (``mac_board_list``)
    because ``core_data``'s ``get_members`` returns names only, and names collide
    across categories. Raises ``RuntimeError`` (not a core-data error) so the API
    layer maps it to 503.
    """
    from core_data.registry import BackendRegistry

    try:
        client = BackendRegistry.get("tdx")._get_client()
    except Exception as exc:
        raise RuntimeError(f"获取板块数据失败（tdx 后端不可用）：{exc}") from exc

    result: dict[str, list[tuple[str, str]]] = {}
    for board_type, label in _BOARD_CATEGORIES.items():
        try:
            df = client.mac_board_list(board_type=board_type)
        except Exception as exc:
            raise RuntimeError(f"获取{label}板块失败：{exc}") from exc
        if df is None or getattr(df, "empty", True):
            result[label] = []
            continue
        boards: list[tuple[str, str]] = []
        for _, row in df.iterrows():
            code = str(row.get("code", "")).strip()
            name = str(row.get("name", "")).strip()
            if code:
                boards.append((code, name or code))
        result[label] = boards
    return result


async def sync_sectors(db: AsyncSession, user_id: int) -> SectorSyncResult:
    """Import every sector board as a ``sector`` instrument, grouped by category.

    For each of the six categories: upsert the boards (numeric code as key) and
    auto-assign each to its category group. Idempotent — re-syncing upserts and
    preserves user-created groups/edits; the category-group link is added only on
    first insert.
    """
    fetched = await asyncio.to_thread(_fetch_sector_boards)
    if not any(fetched.values()):
        raise RuntimeError("未获取到板块数据（tdx 后端不可用或返回为空）。")

    total = 0
    created_total = 0
    linked_total = 0
    category_counts: dict[str, int] = {}

    for label, boards in fetched.items():
        if not boards:
            category_counts[label] = 0
            continue
        # Dedup by numeric code within this category.
        name_by_code: dict[str, str] = {}
        for code, name in boards:
            name_by_code.setdefault(code, name)
        codes = list(name_by_code)
        category_counts[label] = len(codes)
        total += len(codes)

        group, _ = await group_crud.get_or_create_group(db, user_id, _TYPE, label)
        domain = LABEL_TO_DOMAIN[label]

        existing = await instrument_crud.get_instruments_by_codes(
            db, user_id, _TYPE, codes
        )
        pre_existing = set(existing)
        # Boards synced before the column existed have no domain; fill them in
        # here rather than leaving them permanently unroutable.
        for instrument in existing.values():
            if instrument.market != domain:
                instrument.market = domain
        missing = [c for c in codes if c not in existing]
        if missing:
            try:
                async with db.begin_nested():
                    for code in missing:
                        db.add(
                            Instrument(
                                user_id=user_id,
                                type=_TYPE,
                                code=code,
                                name=name_by_code[code],
                                market=domain,
                            )
                        )
                    await db.flush()
                # Refresh after flush to get ids for the link step below.
                existing = await instrument_crud.get_instruments_by_codes(
                    db, user_id, _TYPE, codes
                )
            except IntegrityError:
                existing = await instrument_crud.get_instruments_by_codes(
                    db, user_id, _TYPE, codes
                )
                still_missing = [c for c in missing if c not in existing]
                for code in still_missing:
                    db.add(
                        Instrument(
                            user_id=user_id,
                            type=_TYPE,
                            code=code,
                            name=name_by_code[code],
                            market=domain,
                        )
                    )
                if still_missing:
                    await db.flush()
                    existing = await instrument_crud.get_instruments_by_codes(
                        db, user_id, _TYPE, codes
                    )

        created_total += len(codes) - len(pre_existing)

        instrument_ids = [existing[code].id for code in codes if code in existing]
        already_linked = await group_crud.linked_instrument_ids(
            db, group, instrument_ids
        )
        for code in codes:
            instrument = existing.get(code)
            if instrument and instrument.id not in already_linked:
                db.add(
                    InstrumentGroupLink(
                        group_id=group.id, instrument_id=instrument.id
                    )
                )
                linked_total += 1

    await db.commit()
    logger.info(
        "sector sync complete",
        user_id=user_id,
        created=created_total,
        linked=linked_total,
        total=total,
        categories=category_counts,
    )
    return SectorSyncResult(
        created=created_total,
        linked=linked_total,
        total=total,
        categories=category_counts,
    )
