"""Strategy pools: named, ordered instrument lists strategies run on (global, like strategies).

Reads need an authenticated caller; writes need write scope. Editing a pool's members never resets
the paper account of a strategy using it; a pool in use cannot be deleted (409).
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.crud import strategy_pool as pool_crud
from app.crud.exceptions import ConflictError, ValidationError
from app.models.strategy import StrategyPool
from app.models.user import User

router = APIRouter(prefix="/strategy-pools", tags=["strategy-pools"])

Db = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


class PoolBody(BaseModel):
    name: Any = None
    members: Any = None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def _pool_out(db: AsyncSession, pool: StrategyPool, used_by: list[tuple[int, str]]) -> dict:
    return {
        "id": pool.id,
        "name": pool.name,
        "members": [{"type": t, "code": c} for t, c in await pool_crud.pool_members(db, pool.id)],
        "used_by": [{"id": sid, "name": name} for sid, name in used_by],
        "created_by": pool.created_by,
        "created_at": _iso(pool.created_at),
        "updated_at": _iso(pool.updated_at),
    }


async def _get_or_404(db: AsyncSession, pool_id: int) -> StrategyPool:
    pool = await pool_crud.get_pool(db, pool_id)
    if pool is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Strategy pool not found")
    return pool


def _http_error(exc: Exception) -> HTTPException:
    code = status.HTTP_409_CONFLICT if isinstance(exc, ConflictError) else status.HTTP_422_UNPROCESSABLE_CONTENT
    return HTTPException(status_code=code, detail=str(exc))


@router.get("")
async def list_pools(db: Db, user: CurrentUser):
    used = await pool_crud.users_of(db)
    return [await _pool_out(db, p, used.get(p.id, [])) for p in await pool_crud.list_pools(db)]


@router.get("/{pool_id}")
async def get_pool(pool_id: int, db: Db, user: CurrentUser):
    pool = await _get_or_404(db, pool_id)
    return await _pool_out(db, pool, (await pool_crud.users_of(db, pool.id)).get(pool.id, []))


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_write)])
async def create_pool(body: PoolBody, db: Db, user: CurrentUser):
    try:
        pool = await pool_crud.create_pool(db, body.model_dump(exclude_unset=True), user_id=user.id)
    except (ValidationError, ConflictError) as exc:
        raise _http_error(exc) from exc
    return await _pool_out(db, pool, [])


@router.put("/{pool_id}", dependencies=[Depends(require_write)])
async def update_pool(pool_id: int, body: PoolBody, db: Db, user: CurrentUser):
    pool = await _get_or_404(db, pool_id)
    try:
        pool = await pool_crud.update_pool(db, pool, body.model_dump(exclude_unset=True))
    except (ValidationError, ConflictError) as exc:
        raise _http_error(exc) from exc
    return await _pool_out(db, pool, (await pool_crud.users_of(db, pool.id)).get(pool.id, []))


@router.delete("/{pool_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_write)])
async def delete_pool(pool_id: int, db: Db, user: CurrentUser):
    pool = await _get_or_404(db, pool_id)
    try:
        await pool_crud.delete_pool(db, pool)
    except ConflictError as exc:
        raise _http_error(exc) from exc
