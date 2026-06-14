from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import (
    generate_pat,
    hash_token,
    token_display_prefix,
    validate_scope,
)
from app.models.pat import PersonalAccessToken


def _utcnow() -> datetime:
    # Stored datetime columns are naive UTC (consistent with server_default now()).
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def create_pat(
    session: AsyncSession,
    user_id: int,
    name: str,
    scope: str = "read",
    expires_at: datetime | None = None,
) -> tuple[PersonalAccessToken, str]:
    """Mint a new PAT, persist its hash, and return (record, plaintext).

    The plaintext is returned for one-time display only; it is never stored.
    """
    scope = validate_scope(scope)
    token = generate_pat()
    pat = PersonalAccessToken(
        user_id=user_id,
        name=name,
        token_hash=hash_token(token),
        token_prefix=token_display_prefix(token),
        scopes=scope,
        expires_at=expires_at,
    )
    session.add(pat)
    await session.commit()
    await session.refresh(pat)
    return pat, token


async def get_active_pat_by_hash(
    session: AsyncSession, token_hash: str
) -> PersonalAccessToken | None:
    """Return the matching PAT only if it is neither revoked nor expired."""
    result = await session.execute(
        select(PersonalAccessToken).where(PersonalAccessToken.token_hash == token_hash)
    )
    pat = result.scalar_one_or_none()
    if pat is None:
        return None
    if pat.revoked_at is not None:
        return None
    if pat.expires_at is not None and pat.expires_at <= _utcnow():
        return None
    return pat


async def touch_last_used(
    session: AsyncSession, pat: PersonalAccessToken, throttle_seconds: int = 60
) -> None:
    """Record usage, throttled to avoid a DB write on every request."""
    now = _utcnow()
    if (
        pat.last_used_at is None
        or (now - pat.last_used_at).total_seconds() >= throttle_seconds
    ):
        pat.last_used_at = now
        await session.commit()


async def list_pats(session: AsyncSession, user_id: int) -> list[PersonalAccessToken]:
    result = await session.execute(
        select(PersonalAccessToken)
        .where(PersonalAccessToken.user_id == user_id)
        .order_by(PersonalAccessToken.created_at)
    )
    return list(result.scalars().all())


async def revoke_pat(session: AsyncSession, user_id: int, pat_id: int) -> bool:
    """Revoke a PAT owned by the user. Returns False if it does not exist."""
    result = await session.execute(
        select(PersonalAccessToken).where(
            PersonalAccessToken.id == pat_id,
            PersonalAccessToken.user_id == user_id,
        )
    )
    pat = result.scalar_one_or_none()
    if pat is None:
        return False
    if pat.revoked_at is None:
        pat.revoked_at = _utcnow()
        await session.commit()
    return True
