"""CN ETF option sync + option-chain builder over the tdx backend.

Mirrors ``app.services.futures``: sync pulls the option universe from the
tdx backend (``get_members``) and upserts it into ``instruments``
(``type=option``); the chain explorer then reconstructs the
underlying/expiry/call-put/strike structure by parsing each option's ``symbol``
(name) offline from the persisted rows -- no realtime query.

Scope is ETF options (``cn_etf_option``) for this change. Index / commodity-
futures options are also served by tdx (categories 7 and 4-5-6) but are deferred
to keep this change a faithful ETF-only port (see openspec change
``options-via-tdx``, design Goals/Non-Goals).
"""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from typing import NamedTuple

import structlog
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.instrument import Instrument, InstrumentType

logger = structlog.get_logger()

# The tdx domain synced in this change (ETF options only).
_SYNC_DOMAIN = "cn_etf_option"


# ---------------------------------------------------------------------------
# Symbol parsing
# ---------------------------------------------------------------------------

# Validated on 1108 real ETF-option symbols (2026-07-04): 0 unparsed.
# Format: <underlying><购|沽><month>月[<week>]<strike>  e.g. 创业板ETF购9月3900
# The naming convention is exchange-native and backend-agnostic; tdx surfaces
# the same code/name pair via its ex_list option inventory.
_OPTION_SYMBOL = re.compile(
    r"^(?P<underlying>.+?)(?P<cp>购|沽)(?P<month>\d{1,2})月(?P<week>[A-Z]?)(?P<strike>\d+)$"
)


class ParsedSymbol(NamedTuple):
    """Decomposed option symbol.

    ``cp`` is the raw ``购`` (call) / ``沽`` (put) character; ``week`` is the
    optional weekly letter suffix (empty for the monthly contracts in the
    current feed); ``strike`` keeps the raw digit string so display matches the
    exchange convention (e.g. ``3900`` == ¥3.900).
    """

    underlying: str
    cp: str
    month: str
    week: str
    strike: str


def parse_option_symbol(symbol: str) -> ParsedSymbol | None:
    """Parse a CN option symbol name into its chain components.

    Returns ``None`` when the symbol does not match the naming convention; the
    caller skips it rather than aborting sync / chain building. See design §2.
    """
    match = _OPTION_SYMBOL.match(symbol)
    if match is None:
        return None
    return ParsedSymbol(
        underlying=match.group("underlying"),
        cp=match.group("cp"),
        month=match.group("month"),
        week=match.group("week"),
        strike=match.group("strike"),
    )


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


class SyncResult(BaseModel):
    added: int = 0
    kept: int = 0
    removed: int = 0
    total: int = 0


def _get_tdx_backend():
    """Return the tdx backend, or raise ``RuntimeError`` if it is unavailable.

    Any acquisition failure is normalised to ``RuntimeError`` so the API layer
    maps it to HTTP 503 (not a raw 500) — the same outcome as the member-fetch
    guards below.
    """
    from core_data.registry import BackendRegistry

    try:
        if "tdx" not in BackendRegistry.available():
            raise RuntimeError("tdx backend is not available (tdx not registered?)")
        return BackendRegistry.get("tdx")
    except RuntimeError:
        raise
    except Exception as exc:  # backend construction / registry lookup failure
        raise RuntimeError(f"tdx backend is not available: {exc}") from exc


async def _fetch_members(backend):
    """Fetch ETF option members from tdx off the event loop.

    The first call per process builds tdx's option inventory via a paged
    ``ex_list`` sweep (~130 round trips; memoised in-process and on disk with a
    7-day TTL), so it can be noticeably slower than a warm call.
    """
    try:
        return await asyncio.to_thread(backend.get_members, _SYNC_DOMAIN)
    except Exception:
        logger.warning("Failed to fetch option members", domain=_SYNC_DOMAIN)
        return None


async def sync_options(session: AsyncSession, user_id: int) -> SyncResult:
    """Fetch ETF option contracts from tdx and upsert into instruments.

    - New codes are inserted.
    - Existing codes are kept (including group memberships).
    - Stale codes (in DB but not in tdx) are deleted (cascade removes
      group links / holding) -- matching futures-sync behaviour.

    Aborts (``RuntimeError`` -> HTTP 503) when the member fetch fails, or when
    tdx returns nothing while local options exist, so a backend outage
    never masquerades as a mass delisting.
    """
    backend = _get_tdx_backend()

    members = await _fetch_members(backend)
    if members is None:
        raise RuntimeError(
            f"tdx member fetch failed for {_SYNC_DOMAIN}; aborting option "
            "sync to avoid treating existing instruments as stale."
        )

    remote: dict[str, str] = {}  # code -> name (symbol)
    for _, row in members.iterrows():
        remote[str(row["code"])] = str(row.get("name", row["code"]))

    result = await session.execute(
        select(Instrument).where(
            Instrument.user_id == user_id,
            Instrument.type == InstrumentType.OPTION,
        )
    )
    existing = {inst.code: inst for inst in result.scalars().all()}

    if not remote and existing:
        raise RuntimeError(
            f"tdx returned no {_SYNC_DOMAIN} members but local option "
            "instruments exist; aborting sync to avoid deleting them."
        )

    added = kept = removed = 0
    remote_set = set(remote)

    for code, name in remote.items():
        if code not in existing:
            session.add(
                Instrument(
                    user_id=user_id,
                    type=InstrumentType.OPTION,
                    code=code,
                    name=name,
                )
            )
            added += 1

    for code, inst in existing.items():
        if code in remote_set:
            kept += 1
            continue
        # cascade removes the stale option's group_links / holding.
        await session.delete(inst)
        removed += 1

    await session.commit()

    total = added + kept
    logger.info(
        "Options sync complete",
        user_id=user_id,
        added=added,
        kept=kept,
        removed=removed,
        total=total,
    )
    return SyncResult(added=added, kept=kept, removed=removed, total=total)


# ---------------------------------------------------------------------------
# Chain builder
# ---------------------------------------------------------------------------


class OptionContract(BaseModel):
    code: str
    name: str
    strike: str


class OptionExpiry(BaseModel):
    month: str
    calls: list[OptionContract]
    puts: list[OptionContract]


class UnderlyingChain(BaseModel):
    underlying: str
    expiries: list[OptionExpiry]


class OptionChain(BaseModel):
    underlyings: list[UnderlyingChain]


def _strike_sort_key(contract: OptionContract) -> int:
    """Numeric sort key; ``strike`` is digit-only per the parse regex."""
    return int(contract.strike)


async def build_chain(session: AsyncSession, user_id: int) -> OptionChain:
    """Reconstruct the option chain from persisted ``type=option`` instruments.

    Parses each instrument's name (symbol) and groups by ``underlying → month →
    call/put``, each leaf carrying its ``code``, full ``name`` and ``strike``.
    Symbols that fail to parse are skipped (logged at debug) -- the chain never
    aborts on a single bad name. Months sort numerically; strikes numerically
    within each call/put list.

    Deliberately uncached: re-reading + re-parsing ~1k names is sub-millisecond,
    so a cache would only add stale-data risk (it would have to couple to every
    option-instrument mutation -- sync, manual CRUD -- to stay correct) for no
    measurable gain.

    Grouping keys on ``month`` only (not ``month + week``). The current feed is
    monthly-only, so a ``(month, strike)`` call/put slot is unique. If weekly
    options arrive later (same month/strike, different week letter), include
    ``week`` in the key -- otherwise two weekly contracts would land in the same
    slot. The frontend chain table merges by strike and would drop a duplicate.
    """
    result = await session.execute(
        select(Instrument).where(
            Instrument.user_id == user_id,
            Instrument.type == InstrumentType.OPTION,
        )
    )
    instruments = result.scalars().all()

    # underlying -> month -> {"calls": [...], "puts": [...]}
    tree: dict[str, dict[str, dict[str, list[OptionContract]]]] = defaultdict(
        lambda: defaultdict(lambda: {"calls": [], "puts": []})
    )
    unparsed = 0
    for inst in instruments:
        parsed = parse_option_symbol(inst.name)
        if parsed is None:
            unparsed += 1
            continue
        contract = OptionContract(code=inst.code, name=inst.name, strike=parsed.strike)
        bucket = tree[parsed.underlying][parsed.month]
        (bucket["calls"] if parsed.cp == "购" else bucket["puts"]).append(contract)

    if unparsed:
        logger.debug("options.chain.unparsed", count=unparsed)

    underlyings: list[UnderlyingChain] = []
    for underlying in sorted(tree):
        expiries: list[OptionExpiry] = []
        for month in sorted(tree[underlying], key=int):
            bucket = tree[underlying][month]
            expiries.append(
                OptionExpiry(
                    month=month,
                    calls=sorted(bucket["calls"], key=_strike_sort_key),
                    puts=sorted(bucket["puts"], key=_strike_sort_key),
                )
            )
        underlyings.append(UnderlyingChain(underlying=underlying, expiries=expiries))
    return OptionChain(underlyings=underlyings)
