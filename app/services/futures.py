"""Futures contract synchronization from nanhua backend."""

from __future__ import annotations

import asyncio

import structlog
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.instrument import Instrument, InstrumentType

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


class SyncResult(BaseModel):
    added: int = 0
    kept: int = 0
    removed: int = 0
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
    """
    backend = _get_nanhua_backend()

    # 1. Fetch all member codes from nanhua (concurrent, non-blocking).
    results = await asyncio.gather(*[_fetch_members(backend, d) for d in _DOMAINS])
    remote_codes: dict[str, str] = {}  # code -> name
    for members in results:
        if members is None:
            continue
        for _, row in members.iterrows():
            remote_codes[str(row["code"])] = str(row.get("name", row["code"]))

    # 2. Load existing futures instruments for this user.
    result = await session.execute(
        select(Instrument).where(
            Instrument.user_id == user_id,
            Instrument.type == InstrumentType.FUTURES,
        )
    )
    existing = {inst.code: inst for inst in result.scalars().all()}

    # 3. Diff and apply.
    added = kept = removed = 0
    remote_set = set(remote_codes)

    # Insert new.
    for code, name in remote_codes.items():
        if code not in existing:
            inst = Instrument(
                user_id=user_id,
                type=InstrumentType.FUTURES,
                code=code,
                name=name,
            )
            session.add(inst)
            added += 1

    # Delete stale.
    for code, inst in existing.items():
        if code not in remote_set:
            # cascade removes group_links automatically
            await session.delete(inst)
            removed += 1
        else:
            kept += 1

    await session.commit()

    total = added + kept
    logger.info(
        "Futures sync complete",
        user_id=user_id,
        added=added,
        kept=kept,
        removed=removed,
        total=total,
    )
    return SyncResult(added=added, kept=kept, removed=removed, total=total)
