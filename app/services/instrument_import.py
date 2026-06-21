"""Bulk import / teardown of an A-share index's constituents in instrument mgmt.

Given an index (e.g. ``科创50``), fetch its constituents via core-data and turn
each into a ``cn_stock`` instrument, all placed in a single group named after
the index. Both import and teardown are idempotent and atomic: existing rows are
reused, the network fetch runs outside the DB transaction, and a single commit
covers every write. Existing instruments/links are looked up in batch queries
rather than one-per-constituent.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud import group as group_crud
from app.crud import instrument as instrument_crud
from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType
from core_data import get_members as fetch_members

# Source chain matches ``/market/members``: TDX first (full set since tdx SDK
# >= 2cf7c321), eastmoney as fallback for indices TDX doesn't serve (e.g. 北证50).
_INDEX_SOURCE = ["tdx", "eastmoney"]
# Constituents are A-share stocks, so both the group and instruments are cn_stock.
_CONSTITUENT_TYPE = InstrumentType.CN_STOCK


@dataclass
class GroupRef:
    """Snapshot of a group's identity — stable across the transaction that may
    delete the ORM row, so callers never serialize a detached/deleted object."""

    id: int
    type: InstrumentType
    name: str


@dataclass
class ImportSummary:
    """Outcome of an index-constituent import."""

    group: GroupRef | None
    created: int  # instruments newly created this call
    skipped: int  # constituents that already existed as instruments (reused)
    total: int  # constituents fetched


@dataclass
class DeleteSummary:
    """Outcome of tearing down an index's constituents."""

    group: GroupRef | None  # the deleted group (None if it didn't exist)
    deleted: int  # exclusive instruments removed
    kept: int  # shared instruments preserved (still in other groups)
    total: int  # group members before deletion


def _fetch_constituents(index: str, market: str) -> list[tuple[str, str]]:
    """Return ``[(code, name), ...]`` constituents; runs off the event loop."""
    df = fetch_members(index, market=market, source=_INDEX_SOURCE)
    if df is None or getattr(df, "empty", True):
        return []
    out: list[tuple[str, str]] = []
    for _, row in df.iterrows():
        code = str(row.get("code", "")).strip()
        name = str(row.get("name", "")).strip()
        if code:
            out.append((code, name))
    return out


async def import_index_constituents(
    db: AsyncSession,
    user_id: int,
    index: str,
    market: str = "cn_index",
    group_name: str | None = None,
    commit: bool = True,
) -> ImportSummary:
    """Import every constituent of ``index`` as a ``cn_stock`` instrument.

    The core-data fetch happens first (outside the DB transaction); the writes
    then run in one transaction with a single commit, so a failure rolls back
    the whole import. Existing instruments and links are resolved in batch
    queries, and the new-instrument insert is savepointed so a concurrent import
    of the same index resolves cleanly instead of erroring. An index that
    resolves to no constituents returns an empty summary and creates no group.
    """
    constituents = await asyncio.to_thread(_fetch_constituents, index, market)
    if not constituents:
        return ImportSummary(group=None, created=0, skipped=0, total=0)

    name_by_code: dict[str, str] = dict(constituents)  # dedup by code, keep order
    codes = list(name_by_code)

    group, _ = await group_crud.get_or_create_group(
        db, user_id, _CONSTITUENT_TYPE, group_name or index
    )

    # Batch-fetch instruments that already exist for this user (one query).
    existing = await instrument_crud.get_instruments_by_codes(
        db, user_id, _CONSTITUENT_TYPE, codes
    )
    pre_existing = set(existing)

    missing = [c for c in codes if c not in existing]
    if missing:
        # Insert the missing instruments inside a savepoint: a concurrent import
        # that beats us to a code raises IntegrityError on flush (savepoint rolls
        # back, not the outer txn) → refetch and create whatever is still missing.
        try:
            async with db.begin_nested():
                for code in missing:
                    inst = Instrument(
                        user_id=user_id,
                        type=_CONSTITUENT_TYPE,
                        code=code,
                        name=name_by_code[code],
                    )
                    db.add(inst)
                    existing[code] = inst
                await db.flush()
        except IntegrityError:
            existing = await instrument_crud.get_instruments_by_codes(
                db, user_id, _CONSTITUENT_TYPE, codes
            )
            still_missing = [c for c in missing if c not in existing]
            for code in still_missing:
                inst = Instrument(
                    user_id=user_id,
                    type=_CONSTITUENT_TYPE,
                    code=code,
                    name=name_by_code[code],
                )
                db.add(inst)
                existing[code] = inst
            if still_missing:
                await db.flush()

    created = len(codes) - len(pre_existing)
    skipped = len(pre_existing)

    # Batch-check existing links (one query), then add only the missing ones.
    instrument_ids = [existing[code].id for code in codes]
    already_linked = await group_crud.linked_instrument_ids(db, group, instrument_ids)
    for code in codes:
        instrument = existing[code]
        if instrument.id not in already_linked:
            db.add(InstrumentGroupLink(group_id=group.id, instrument_id=instrument.id))

    if commit:
        await db.commit()
    return ImportSummary(
        group=GroupRef(id=group.id, type=group.type, name=group.name),
        created=created,
        skipped=skipped,
        total=len(codes),
    )


async def delete_index_constituents(
    db: AsyncSession,
    user_id: int,
    index: str,
    group_name: str | None = None,
) -> DeleteSummary:
    """Tear down an index's tracking: delete its group and exclusive instruments.

    Members that belong only to this group are deleted (cascade clears their
    links and any holding). Members shared with other groups are preserved —
    their link to this group is removed by the group's cascade delete while
    their other memberships stay intact. A missing group is a no-op. The group
    identity is snapshotted before deletion so the response doesn't reference a
    deleted ORM row.
    """
    group = await group_crud.get_group_by_name(
        db, user_id, _CONSTITUENT_TYPE, group_name or index
    )
    if group is None:
        return DeleteSummary(group=None, deleted=0, kept=0, total=0)

    ref = GroupRef(id=group.id, type=group.type, name=group.name)
    members = await group_crud.list_group_instruments(db, group)
    exclusive = await group_crud.exclusive_members(db, group)
    for instrument in exclusive:
        await db.delete(instrument)
    await db.delete(group)
    await db.commit()

    deleted = len(exclusive)
    return DeleteSummary(
        group=ref,
        deleted=deleted,
        kept=len(members) - deleted,
        total=len(members),
    )


async def import_sector_constituents(
    db: AsyncSession,
    user_id: int,
    category: str = "cn_sw_l2",
) -> ImportSummary:
    """Import every board's constituent stocks for a sector category (default
    申万二级). Each board's constituents land in a group named after the board,
    so the user gets a ready-made classification.

    Reuses :func:`import_index_constituents` per board with ``commit=False`` so
    the entire batch is one atomic transaction — a failure rolls back all boards,
    not just the current one. The ``market=category`` reuse is deliberate:
    ``_fetch_constituents`` passes ``source=["tdx", "eastmoney"]``, and tdx
    serves sector domains (``cn_sw_l2`` etc.), so board names resolve correctly
    even though the function was originally designed for ``cn_index``.

    Returns an aggregate summary; ``group`` is ``None`` (multiple groups created).
    """
    boards = await asyncio.to_thread(fetch_members, category, source="tdx")
    if boards is None or getattr(boards, "empty", True):
        return ImportSummary(group=None, created=0, skipped=0, total=0)

    board_names = [str(n) for n in boards["name"].tolist()]

    created_total = 0
    skipped_total = 0
    grand_total = 0
    for name in board_names:
        summary = await import_index_constituents(
            db, user_id, name, market=category, group_name=name, commit=False
        )
        created_total += summary.created
        skipped_total += summary.skipped
        grand_total += summary.total

    await db.commit()
    return ImportSummary(
        group=None,
        created=created_total,
        skipped=skipped_total,
        total=grand_total,
    )
