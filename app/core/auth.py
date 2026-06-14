from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.security import PAT_PREFIX, WRITE_SCOPE, hash_token
from app.crud.pat import get_active_pat_by_hash, touch_last_used
from app.crud.user import get_user_by_id, get_user_by_username
from app.models.user import User

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")


@dataclass
class Principal:
    """The authenticated user together with the scope of the credential used."""

    user: User
    scope: str



def create_access_token(username: str, settings: Settings) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=settings.access_token_expire_minutes)
    payload = {"sub": username, "exp": expire}
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def create_refresh_token(username: str, settings: Settings) -> str:
    expire = datetime.now(timezone.utc) + timedelta(days=settings.refresh_token_expire_days)
    payload = {"sub": username, "exp": expire}
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_token(token: str, settings: Settings) -> dict:
    return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])


async def get_current_principal(
    token: str = Depends(oauth2_scheme),
    settings: Settings = Depends(get_settings),
    db: AsyncSession = Depends(get_db),
) -> Principal:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )

    # Personal access token path: dispatched purely on the token's shape so JWT
    # requests never incur a PAT lookup.
    if token.startswith(PAT_PREFIX):
        pat = await get_active_pat_by_hash(db, hash_token(token))
        if pat is None:
            raise credentials_exception
        user = await get_user_by_id(db, pat.user_id)
        if user is None or not user.is_active:
            raise credentials_exception
        await touch_last_used(db, pat)
        return Principal(user=user, scope=pat.scopes)

    # JWT path: unchanged behavior. Interactive sessions carry full write scope.
    try:
        payload = decode_token(token, settings)
        username: str | None = payload.get("sub")
        if username is None:
            raise credentials_exception
    except jwt.PyJWTError:
        raise credentials_exception

    user = await get_user_by_username(db, username)
    if user is None:
        raise credentials_exception
    if not user.is_active:
        raise credentials_exception
    return Principal(user=user, scope=WRITE_SCOPE)


async def get_current_user(
    principal: Principal = Depends(get_current_principal),
) -> User:
    return principal.user


async def require_write(
    principal: Principal = Depends(get_current_principal),
) -> Principal:
    """Guard state-changing endpoints against read-only credentials."""
    if principal.scope != WRITE_SCOPE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This token does not have write access",
        )
    return principal
