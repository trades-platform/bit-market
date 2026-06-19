"""Sync the 港股通 (HK Stock-Connect) constituents into hk_stock instruments.

Fetches the Stock-Connect member list via core-data (served by the baidu
backend) and turns each constituent into an ``hk_stock`` instrument, all placed
in a single ``港股通`` group. Mirrors the index-constituent import: the network
fetch runs outside the DB transaction, existing rows are reused, and a single
commit covers every write. Unlike the futures sync it never deletes instruments
— 港股通 is a curated subset of HK names a user may also track individually, so
membership is additive (only the group link is managed).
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
from core_data import get_members as fetch_members
from core_data.errors import CoreDataError

logger = structlog.get_logger()

# baidu is the only backend that serves the 港股通 member list.
_HK_CONNECT_SOURCE = ["baidu"]
# All constituents land in this single group for easy management.
_HK_CONNECT_GROUP = "港股通"
_TYPE = InstrumentType.HK_STOCK


class HkConnectSyncResult(BaseModel):
    created: int = 0  # instruments newly created this call
    linked: int = 0  # constituents added to the 港股通 group this call
    skipped: int = 0  # constituents that already existed as instruments (reused)
    total: int = 0  # constituents fetched
    group: str = _HK_CONNECT_GROUP


def _fetch_hk_connect() -> list[tuple[str, str]]:
    """Return ``[(code, name), ...]`` 港股通 constituents; runs off the event loop.

    Raises ``RuntimeError`` (not a core-data error) when the baidu backend is
    unavailable or the fetch fails, so the API layer maps it to a 503.
    """
    try:
        df = fetch_members("hk_stock", market="hk_stock", source=_HK_CONNECT_SOURCE)
    except CoreDataError as exc:
        raise RuntimeError(f"获取港股通成分股失败：{exc}") from exc
    if df is None or getattr(df, "empty", True):
        return []
    out: list[tuple[str, str]] = []
    for _, row in df.iterrows():
        code = str(row.get("code", "")).strip()
        name = str(row.get("name", "")).strip()
        if code:
            out.append((code, name or code))
    return out


async def sync_hk_connect(db: AsyncSession, user_id: int) -> HkConnectSyncResult:
    """Import every 港股通 constituent as an ``hk_stock`` instrument.

    The core-data fetch happens first (outside the DB transaction); the writes
    then run in one transaction with a single commit, so a failure rolls back the
    whole import. Existing instruments and links are resolved in batch queries,
    and the new-instrument insert is savepointed so a concurrent sync resolves
    cleanly instead of erroring.
    """
    constituents = await asyncio.to_thread(_fetch_hk_connect)
    if not constituents:
        raise RuntimeError("未获取到港股通成分股（baidu 后端不可用或返回为空）。")

    name_by_code: dict[str, str] = dict(constituents)  # dedup by code, keep order
    codes = list(name_by_code)

    group, _ = await group_crud.get_or_create_group(
        db, user_id, _TYPE, _HK_CONNECT_GROUP
    )

    # Batch-fetch instruments that already exist for this user (one query).
    existing = await instrument_crud.get_instruments_by_codes(db, user_id, _TYPE, codes)
    pre_existing = set(existing)

    missing = [c for c in codes if c not in existing]
    if missing:
        # Insert the missing instruments inside a savepoint: a concurrent sync
        # that beats us to a code raises IntegrityError on flush (savepoint rolls
        # back, not the outer txn) → refetch and create whatever is still missing.
        try:
            async with db.begin_nested():
                for code in missing:
                    inst = Instrument(
                        user_id=user_id,
                        type=_TYPE,
                        code=code,
                        name=name_by_code[code],
                    )
                    db.add(inst)
                    existing[code] = inst
                await db.flush()
        except IntegrityError:
            existing = await instrument_crud.get_instruments_by_codes(
                db, user_id, _TYPE, codes
            )
            still_missing = [c for c in missing if c not in existing]
            for code in still_missing:
                inst = Instrument(
                    user_id=user_id,
                    type=_TYPE,
                    code=code,
                    name=name_by_code[code],
                )
                db.add(inst)
                existing[code] = inst
            if still_missing:
                await db.flush()

    created = len(codes) - len(pre_existing)

    # Batch-check existing links (one query), then add only the missing ones.
    instrument_ids = [existing[code].id for code in codes]
    already_linked = await group_crud.linked_instrument_ids(db, group, instrument_ids)
    linked = 0
    for code in codes:
        instrument = existing[code]
        if instrument.id not in already_linked:
            db.add(InstrumentGroupLink(group_id=group.id, instrument_id=instrument.id))
            linked += 1

    await db.commit()
    logger.info(
        "HK connect sync complete",
        user_id=user_id,
        created=created,
        linked=linked,
        skipped=len(pre_existing),
        total=len(codes),
    )
    return HkConnectSyncResult(
        created=created,
        linked=linked,
        skipped=len(pre_existing),
        total=len(codes),
    )
