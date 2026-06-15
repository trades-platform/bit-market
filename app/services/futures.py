"""Futures contract synchronization from nanhua backend."""

from __future__ import annotations

import asyncio
import re
from collections import Counter

import structlog
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType

logger = structlog.get_logger()

# The three nanhua domains to sync.
_DOMAINS = ["cn_future_main", "cn_future_index", "cn_future_continuous"]

#: Futures category -> nanhua market domain.
FUTURES_CATEGORY_DOMAINS: dict[str, str] = {
    "index": "cn_future_index",  # 期货指数 (XX8888)
    "continuous": "cn_future_continuous",  # 主力连续 (XX9999)
    "main": "cn_future_main",  # 主力合约 (dated, e.g. au2608)
}


def classify_future_category(code: str) -> str:
    """Classify a futures code into ``index`` / ``continuous`` / ``main`` by suffix."""
    upper = code.upper()
    if upper.endswith("8888"):
        return "index"
    if upper.endswith("9999"):
        return "continuous"
    return "main"


def future_domain_for_code(code: str) -> str:
    """Return the nanhua market domain for a futures code."""
    return FUTURES_CATEGORY_DOMAINS[classify_future_category(code)]


_DATED_CONTRACT = re.compile(r"^([A-Za-z]+)\d+$")


def _product_root(code: str) -> str:
    """Product root of a dated futures code (the alphabetic product prefix).

    ``au2608`` -> ``AU``. Used to match a rolled-over dated main contract to the
    product's new dominant contract (e.g. ``au2610``) so group memberships can be
    carried across the roll. Codes that are not ``<letters><digits>`` (so have no
    well-defined product root) are returned uppercased and unchanged, ensuring a
    root is never empty or digit-terminated.
    """
    match = _DATED_CONTRACT.match(code)
    return (match.group(1) if match else code).upper()


class SyncResult(BaseModel):
    added: int = 0
    kept: int = 0
    removed: int = 0
    migrated: int = 0
    total: int = 0


def _get_nanhua_backend():
    """Return the nanhua backend or raise if unavailable."""
    from core_data.registry import BackendRegistry

    if "nanhua" not in BackendRegistry.available():
        raise RuntimeError("nanhua backend is not available (SDK not installed?)")
    return BackendRegistry.get("nanhua")


async def _fetch_members(backend, domain: str):
    """Fetch members from nanhua in a thread to avoid blocking the event loop."""
    try:
        return await asyncio.to_thread(backend.get_members, domain)
    except Exception:
        logger.warning("Failed to fetch members", domain=domain)
        return None


async def sync_futures(session: AsyncSession, user_id: int) -> SyncResult:
    """Fetch all futures contracts from nanhua and upsert into instruments.

    - New codes are inserted.
    - Existing codes are kept (including group memberships).
    - Stale codes (in DB but not in nanhua) are deleted.

    Main-contract rollover: a dated dominant contract (``cn_future_main``, e.g.
    ``au2608``) drops out of nanhua's member list once the dominant contract rolls
    to a new month (``au2610``). Rather than silently dropping the old contract's
    group memberships, they are carried over to the product's new dominant
    contract before the stale one is deleted.
    """
    backend = _get_nanhua_backend()

    # 1. Fetch all member codes from nanhua (concurrent, non-blocking). A domain
    #    that fails to fetch returns None; treat that as "unknown", not "empty" --
    #    proceeding with an incomplete remote set would make every existing
    #    instrument look stale and delete it.
    fetched = dict(
        zip(
            _DOMAINS,
            await asyncio.gather(*[_fetch_members(backend, d) for d in _DOMAINS]),
        )
    )
    failed = [d for d, members in fetched.items() if members is None]
    if failed:
        raise RuntimeError(
            f"nanhua member fetch failed for {failed}; aborting futures sync "
            "to avoid treating existing instruments as stale."
        )

    remote_codes: dict[str, str] = {}  # code -> name
    remote_count_by_domain: dict[str, int] = {
        d: len(members) for d, members in fetched.items()
    }
    for members in fetched.values():
        for _, row in members.iterrows():
            remote_codes[str(row["code"])] = str(row.get("name", row["code"]))

    # 2. Load existing futures instruments for this user (eager-load group links
    #    so rollover migration can read memberships without a lazy load).
    result = await session.execute(
        select(Instrument)
        .where(
            Instrument.user_id == user_id,
            Instrument.type == InstrumentType.FUTURES,
        )
        .options(selectinload(Instrument.group_links))
    )
    existing = {inst.code: inst for inst in result.scalars().all()}

    # Refuse to delete when nanhua returned an empty member list for a category
    # we already hold instruments in: an empty result there is almost always a
    # backend outage masquerading as success, not a real delisting.
    local_count_by_domain = Counter(future_domain_for_code(code) for code in existing)
    empty_with_local = [
        d
        for d in _DOMAINS
        if remote_count_by_domain[d] == 0 and local_count_by_domain.get(d, 0) > 0
    ]
    if empty_with_local:
        raise RuntimeError(
            f"nanhua returned no members for {empty_with_local} but local futures "
            "instruments exist in those categories; aborting sync to avoid "
            "deleting them."
        )

    # 3. Diff and apply.
    added = kept = removed = migrated = 0
    remote_set = set(remote_codes)

    # Insert new; track new instruments by code so memberships from a rolled-over
    # main contract can be attached to a brand-new dominant contract.
    new_instruments: dict[str, Instrument] = {}
    for code, name in remote_codes.items():
        if code not in existing:
            inst = Instrument(
                user_id=user_id,
                type=InstrumentType.FUTURES,
                code=code,
                name=name,
                # Pre-initialize the collection as loaded so rollover migration
                # can read/append group_links without a lazy load. Pending new
                # instruments aren't covered by the selectinload above; once an
                # ``await session.delete(...)`` autoflushes them to persistent,
                # touching the relationship would otherwise fire a forbidden
                # sync lazy load under the async session (MissingGreenlet).
                group_links=[],
            )
            session.add(inst)
            new_instruments[code] = inst
            added += 1

    # Current dominant dated main contract per product (e.g. AU -> au2610), used
    # as the migration target when an old dated main rolls out.
    remote_main_by_product: dict[str, str] = {
        _product_root(code): code
        for code in remote_codes
        if classify_future_category(code) == "main"
    }

    # Delete stale; migrate group memberships for rolled-over main contracts.
    for code, inst in existing.items():
        if code in remote_set:
            kept += 1
            continue

        if classify_future_category(code) == "main":
            target_code = remote_main_by_product.get(_product_root(code))
            target = (
                existing.get(target_code) or new_instruments.get(target_code)
                if target_code
                else None
            )
            if target is not None and _migrate_group_links(inst, target):
                migrated += 1

        # cascade removes the old contract's group_links/holding automatically
        await session.delete(inst)
        removed += 1

    await session.commit()

    total = added + kept
    logger.info(
        "Futures sync complete",
        user_id=user_id,
        added=added,
        kept=kept,
        removed=removed,
        migrated=migrated,
        total=total,
    )
    return SyncResult(
        added=added, kept=kept, removed=removed, migrated=migrated, total=total
    )


def _migrate_group_links(source: Instrument, target: Instrument) -> bool:
    """Carry ``source``'s group memberships over to ``target``.

    Adds a link on ``target`` for every group ``source`` belongs to that
    ``target`` is not already in (the stale ``source`` links are removed by the
    cascade when it is deleted). Returns True if at least one membership moved.
    Both instruments' ``group_links`` must be loaded by the caller.
    """
    target_group_ids = {link.group_id for link in target.group_links}
    moved = False
    for link in source.group_links:
        if link.group_id in target_group_ids:
            continue
        target.group_links.append(InstrumentGroupLink(group_id=link.group_id))
        target_group_ids.add(link.group_id)
        moved = True
    return moved

