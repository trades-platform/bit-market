"""CRUD for strategy pools: named, ordered instrument lists strategies run on (global).

A pool is read live at each run, so editing its members never resets a strategy's paper account
(members removed but still held are sold by the rules). A pool a strategy uses cannot be deleted.
"""

from __future__ import annotations

import structlog
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.crud.exceptions import ConflictError, ValidationError
from app.models.instrument import InstrumentType
from app.models.strategy import Strategy, StrategyDay, StrategyPool, StrategyPoolMember

logger = structlog.get_logger(__name__)

MAX_NAME_LENGTH = 255
MAX_CODE_LENGTH = 32
MAX_MEMBERS = 500
LEGACY_POOL_KINDS = ("group", "list")


def _fail(field: str, message: str) -> None:
    raise ValidationError(f"{field}: {message}")


def check_name(name) -> str:
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_NAME_LENGTH:
        _fail("name", f"must be a non-empty string of at most {MAX_NAME_LENGTH} characters")
    return name.strip()


def check_members(members) -> list[dict]:
    """Normalised ``[{"type", "code"}]`` in the given order (the ranking's tie-break order)."""
    if not isinstance(members, list):
        _fail("members", 'must be a list of {"type": ..., "code": ...}')
    if len(members) > MAX_MEMBERS:
        _fail("members", f"at most {MAX_MEMBERS} entries")
    valid_types = {t.value for t in InstrumentType}
    seen: dict[str, list[str]] = {}
    out = []
    for entry in members:
        if not isinstance(entry, dict) or not isinstance(entry.get("code"), str) or not entry["code"].strip():
            _fail("members", 'each entry must be {"type": ..., "code": ...}')
        code = entry["code"].strip()
        if len(code) > MAX_CODE_LENGTH:
            _fail("members", f"code {code[:MAX_CODE_LENGTH]}… is longer than {MAX_CODE_LENGTH}")
        type_value = entry.get("type")
        if not isinstance(type_value, str) or type_value not in valid_types:
            _fail("members", f"unknown instrument type {type_value!r} for {code}")
        seen.setdefault(code, []).append(type_value)
        out.append({"type": type_value, "code": code})
    duplicates = {c: t for c, t in seen.items() if len(t) > 1}
    if duplicates:
        listed = "; ".join(f"{c} ({', '.join(t)})" for c, t in duplicates.items())
        _fail("members", f"标的池中代码重复: {listed}; 请保留一个")
    return out


async def list_pools(db: AsyncSession) -> list[StrategyPool]:
    return list((await db.execute(select(StrategyPool).order_by(StrategyPool.id))).scalars())


async def get_pool(db: AsyncSession, pool_id: int) -> StrategyPool | None:
    return await db.get(StrategyPool, pool_id)


async def pool_members(db: AsyncSession, pool_id: int) -> list[tuple[str, str]]:
    """``(type, code)`` entries in their order."""
    rows = await db.execute(
        select(StrategyPoolMember.type, StrategyPoolMember.code)
        .where(StrategyPoolMember.pool_id == pool_id)
        .order_by(StrategyPoolMember.position)
    )
    return [(str(t), str(c)) for t, c in rows.all()]


async def users_of(db: AsyncSession, pool_id: int | None = None) -> dict[int, list[tuple[int, str]]]:
    """pool id → ``(strategy id, name)`` of the strategies running on it."""
    stmt = select(Strategy.pool_id, Strategy.id, Strategy.name).where(Strategy.pool_kind == "pool")
    if pool_id is not None:
        stmt = stmt.where(Strategy.pool_id == pool_id)
    out: dict[int, list[tuple[int, str]]] = {}
    for pid, sid, name in (await db.execute(stmt.order_by(Strategy.id))).all():
        out.setdefault(pid, []).append((sid, name))
    return out


async def _name_taken(db: AsyncSession, name: str, current_id: int | None) -> bool:
    clash = await db.scalar(select(StrategyPool.id).where(StrategyPool.name == name))
    return clash is not None and clash != current_id


def _member_rows(pool_id: int, members: list[dict]) -> list[StrategyPoolMember]:
    return [
        StrategyPoolMember(pool_id=pool_id, position=i, type=m["type"], code=m["code"])
        for i, m in enumerate(members)
    ]


async def create_pool(db: AsyncSession, values: dict, *, user_id: int | None) -> StrategyPool:
    name = check_name(values.get("name"))
    members = check_members(values.get("members", []))
    if await _name_taken(db, name, None):
        raise ConflictError(f"a pool named {name!r} already exists")
    pool = StrategyPool(name=name, created_by=user_id)
    db.add(pool)
    try:
        await db.flush()
        db.add_all(_member_rows(pool.id, members))
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(f"a pool named {name!r} already exists") from exc
    await db.refresh(pool)
    return pool


async def _required_size(db: AsyncSession, pool_id: int) -> tuple[int, str] | None:
    """The fewest members the strategies on this pool can run with, and the strategy needing most."""
    from app.services.strategy.momentum import PRESETS

    rows = await db.execute(
        select(Strategy.name, Strategy.preset).where(Strategy.pool_kind == "pool", Strategy.pool_id == pool_id)
    )
    needs = [(max(PRESETS[p].top_k if p in PRESETS else 1, 1), n) for n, p in rows.all()]
    return max(needs) if needs else None


async def update_pool(db: AsyncSession, pool: StrategyPool, changes: dict) -> StrategyPool:
    """Rename and/or replace the members (an absent key keeps that part)."""
    name = pool.name
    if "name" in changes:
        name = check_name(changes["name"])
        if await _name_taken(db, name, pool.id):
            raise ConflictError(f"a pool named {name!r} already exists")
        pool.name = name
    if "members" in changes:
        members = check_members(changes["members"])
        # Fewer members than top_k (or none) would fail every run, and could not sell what is held.
        required = await _required_size(db, pool.id)
        if required is not None and len(members) < required[0]:
            _fail("members", f"标的池正被策略「{required[1]}」使用, 至少需要 {required[0]} 只标的")
        await db.execute(delete(StrategyPoolMember).where(StrategyPoolMember.pool_id == pool.id))
        db.add_all(_member_rows(pool.id, members))
        pool.updated_at = func.now()
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(f"a pool named {name!r} already exists") from exc
    await db.refresh(pool)
    return pool


async def delete_pool(db: AsyncSession, pool: StrategyPool) -> None:
    name = pool.name
    used = (await users_of(db, pool.id)).get(pool.id, [])
    if used:
        names = "、".join(n for _, n in used)
        raise ConflictError(f"标的池「{name}」正被策略使用: {names}; 请先为这些策略改选标的池")
    await db.execute(delete(StrategyPoolMember).where(StrategyPoolMember.pool_id == pool.id))
    await db.delete(pool)
    try:
        await db.commit()
    except IntegrityError as exc:
        # A strategy was pointed at the pool meanwhile (the foreign key refused the delete).
        await db.rollback()
        raise ConflictError(f"标的池「{name}」正被策略使用; 请先为这些策略改选标的池") from exc


# --------------------------------------------------------------------------- legacy migration

MIGRATION_ATTEMPTS = 5


async def _free_name(db: AsyncSession, base: str) -> str:
    name, n = base, 1
    while await _name_taken(db, name, None):
        n += 1
        suffix = f" ({n})"
        name = base[: MAX_NAME_LENGTH - len(suffix)] + suffix
    return name


def _legacy_list_entries(strategy_id: int, codes) -> list[tuple[str, str]]:
    """A legacy list's valid entries; a malformed one (rows can be DB-edited) is dropped, logged."""
    valid_types = {t.value for t in InstrumentType}
    out = []
    for entry in codes if isinstance(codes, list) else []:
        type_value = entry.get("type") if isinstance(entry, dict) else None
        code = entry.get("code") if isinstance(entry, dict) else None
        if isinstance(code, str) and code.strip() and len(code.strip()) <= MAX_CODE_LENGTH and type_value in valid_types:
            out.append((type_value, code.strip()))
        else:
            logger.warning("strategy_pool.migrate_dropped_entry", strategy_id=strategy_id, entry=repr(entry)[:100])
    return out


async def _migrate_one(db: AsyncSession, strategy_id: int) -> bool:
    from app.crud.strategy import book_key
    from app.services.scheduler.universe import resolve_universe

    row = await db.get(Strategy, strategy_id)
    if row is None or row.pool_kind not in LEGACY_POOL_KINDS:
        return False
    try:
        old_key = book_key(row)
    except (TypeError, KeyError, AttributeError):
        old_key = None  # malformed pool_codes: no run could key (or store) a day under it
    if row.pool_kind == "list":
        entries = _legacy_list_entries(row.id, row.pool_codes)
    elif row.group_id is None:
        entries = []
    else:
        # The order a group pool ran in: its current members by code.
        members = await resolve_universe(db, group_id=row.group_id)
        entries = [(m.type, m.code) for m in sorted(members, key=lambda m: (m.code, m.type))]
    base = (row.name or "").strip()[:MAX_NAME_LENGTH] or f"pool-{row.id}"
    pool = StrategyPool(name=await _free_name(db, base), created_by=row.created_by)
    db.add(pool)
    await db.flush()
    seen: set[str] = set()
    unique = [(t, c) for t, c in entries if not (c in seen or seen.add(c))]
    db.add_all(_member_rows(pool.id, [{"type": t, "code": c} for t, c in unique]))
    # Guarded: another process converting the same strategy first makes this a no-op (rolled back).
    converted = await db.execute(
        update(Strategy)
        .where(Strategy.id == row.id, Strategy.pool_kind.in_(LEGACY_POOL_KINDS))
        .values(pool_kind="pool", pool_id=pool.id, group_id=None, pool_codes=[])
        .execution_options(synchronize_session=False)
    )
    if not converted.rowcount:
        await db.rollback()
        return False
    await db.refresh(row)
    if old_key is not None:
        # The stored account stays valid: same members, same order.
        await db.execute(
            update(StrategyDay)
            .where(StrategyDay.strategy_id == row.id, StrategyDay.book_key == old_key)
            .values(book_key=book_key(row))
        )
    await db.commit()
    logger.info("strategy_pool.migrated", strategy_id=row.id, pool_id=pool.id, members=len(unique))
    return True


async def migrate_legacy_pools(session_factory: async_sessionmaker) -> int:
    """Convert every legacy ``group`` / ``list`` strategy to a pool of the same name (idempotent).

    Runs at every process start; one bad row is logged and left as is, never blocking startup.
    """
    async with session_factory() as db:
        ids = list(await db.scalars(select(Strategy.id).where(Strategy.pool_kind.in_(LEGACY_POOL_KINDS))))
    migrated = 0
    for strategy_id in ids:
        for _ in range(MIGRATION_ATTEMPTS):
            async with session_factory() as db:
                try:
                    migrated += await _migrate_one(db, strategy_id)
                    break
                except IntegrityError:
                    # A concurrent process took the chosen pool name: re-check the row, pick again.
                    await db.rollback()
                except Exception:
                    await db.rollback()
                    logger.exception("strategy_pool.migrate_failed", strategy_id=strategy_id)
                    break
    return migrated
