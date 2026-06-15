from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import Principal, get_current_user, require_write
from app.core.database import get_db
from app.core.security import READ_SCOPE, VALID_SCOPES
from app.crud import pat as pat_crud
from app.models.user import User

router = APIRouter(prefix="/pat", tags=["personal-access-tokens"])


class PatCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    scope: str = READ_SCOPE
    expires_days: int | None = Field(default=None, ge=1)


class PatResponse(BaseModel):
    id: int
    name: str
    scope: str
    token_prefix: str
    created_at: datetime | None
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None


class PatCreateResponse(PatResponse):
    # The plaintext token is returned exactly once, on creation.
    token: str


def _to_response(pat) -> PatResponse:
    return PatResponse(
        id=pat.id,
        name=pat.name,
        scope=pat.scopes,
        token_prefix=pat.token_prefix,
        created_at=pat.created_at,
        last_used_at=pat.last_used_at,
        expires_at=pat.expires_at,
        revoked_at=pat.revoked_at,
    )


@router.get("", response_model=list[PatResponse])
async def list_tokens(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    pats = await pat_crud.list_pats(db, user.id)
    return [_to_response(p) for p in pats]


@router.post(
    "",
    response_model=PatCreateResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_write)],
)
async def create_token(
    body: PatCreate,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_write),
):
    if body.scope not in VALID_SCOPES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid scope '{body.scope}'; expected one of {sorted(VALID_SCOPES)}",
        )
    expires_at: datetime | None = None
    if body.expires_days is not None:
        # Stored datetimes are naive UTC (see crud._utcnow).
        expires_at = (
            datetime.now(timezone.utc) + timedelta(days=body.expires_days)
        ).replace(tzinfo=None)

    pat, token = await pat_crud.create_pat(
        db, principal.user.id, body.name, scope=body.scope, expires_at=expires_at
    )
    return PatCreateResponse(token=token, **_to_response(pat).model_dump())


@router.delete(
    "/{pat_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_write)],
)
async def revoke_token(
    pat_id: int,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_write),
):
    revoked = await pat_crud.revoke_pat(db, principal.user.id, pat_id)
    if not revoked:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Token not found"
        )
