"""Admin-managed LLM provider preset endpoints."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.crypto import decrypt
from app.core.database import get_db
from app.crud import llm_provider as provider_crud
from app.crud.exceptions import ConflictError, ValidationError
from app.models.llm_provider import LlmProvider
from app.models.user import User
from app.services.llm_client import test_connection

router = APIRouter(prefix="/llm-providers", tags=["llm-providers"])

Protocol = Literal["openai", "anthropic"]


class LlmProviderCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    type: str = Field(min_length=1, max_length=32)
    protocol: Protocol = "openai"
    base_url: str = Field(min_length=1, max_length=512)
    api_key: str = Field(min_length=1)
    model: str = Field(min_length=1, max_length=128)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    system_prompt: str = ""
    is_default: bool = False
    enabled: bool = True


class LlmProviderUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    type: str | None = Field(default=None, min_length=1, max_length=32)
    protocol: Protocol | None = None
    base_url: str | None = Field(default=None, min_length=1, max_length=512)
    # Omit or leave blank to keep the stored key; supply a value to replace it.
    api_key: str | None = None
    model: str | None = Field(default=None, min_length=1, max_length=128)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    system_prompt: str | None = None
    is_default: bool | None = None
    enabled: bool | None = None


class LlmProviderResponse(BaseModel):
    id: int
    name: str
    type: str
    protocol: str
    base_url: str
    model: str
    temperature: float
    system_prompt: str
    is_default: bool
    enabled: bool
    # Masked hint only; the plaintext key is never returned.
    key_hint: str

    model_config = {"from_attributes": True}


class ConnectivityTestRequest(BaseModel):
    protocol: Protocol = "openai"
    base_url: str = Field(min_length=1, max_length=512)
    api_key: str = Field(min_length=1)
    model: str = Field(min_length=1, max_length=128)


class ConnectivityTestResponse(BaseModel):
    ok: bool
    status: int | None = None
    message: str
    tool_support: Literal["yes", "no", "unknown"] = "unknown"


@router.post(
    "",
    response_model=LlmProviderResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_write)],
)
async def create_provider(
    body: LlmProviderCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    try:
        return await provider_crud.create_provider(db, **body.model_dump())
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("", response_model=list[LlmProviderResponse])
async def list_providers(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await provider_crud.list_providers(db)


@router.post(
    "/test",
    response_model=ConnectivityTestResponse,
    dependencies=[Depends(require_write)],
)
async def test_provider_draft(
    body: ConnectivityTestRequest,
    user: User = Depends(get_current_user),
):
    """Test an unsaved draft using the plaintext key supplied in the request."""
    result = await test_connection(
        protocol=body.protocol,
        base_url=body.base_url,
        api_key=body.api_key,
        model=body.model,
    )
    return ConnectivityTestResponse(
        ok=result.ok,
        status=result.status,
        message=result.message,
        tool_support=result.tool_support,
    )


async def _get_or_404(db: AsyncSession, provider_id: int) -> LlmProvider:
    provider = await provider_crud.get_provider(db, provider_id)
    if provider is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found"
        )
    return provider


@router.post(
    "/{provider_id}/test",
    response_model=ConnectivityTestResponse,
    dependencies=[Depends(require_write)],
)
async def test_provider_saved(
    provider_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Test a saved provider using its stored (decrypted) key."""
    provider = await _get_or_404(db, provider_id)
    result = await test_connection(
        protocol=provider.protocol,
        base_url=provider.base_url,
        api_key=decrypt(provider.api_key),
        model=provider.model,
    )
    return ConnectivityTestResponse(
        ok=result.ok,
        status=result.status,
        message=result.message,
        tool_support=result.tool_support,
    )


@router.get("/{provider_id}", response_model=LlmProviderResponse)
async def get_provider(
    provider_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await _get_or_404(db, provider_id)


@router.put(
    "/{provider_id}",
    response_model=LlmProviderResponse,
    dependencies=[Depends(require_write)],
)
async def update_provider(
    provider_id: int,
    body: LlmProviderUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    provider = await _get_or_404(db, provider_id)
    try:
        return await provider_crud.update_provider(
            db, provider, **body.model_dump(exclude_unset=True)
        )
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.post(
    "/{provider_id}/default",
    response_model=LlmProviderResponse,
    dependencies=[Depends(require_write)],
)
async def set_default_provider(
    provider_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    provider = await _get_or_404(db, provider_id)
    try:
        return await provider_crud.set_default(db, provider)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        )


@router.delete(
    "/{provider_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_write)],
)
async def delete_provider(
    provider_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    provider = await _get_or_404(db, provider_id)
    await provider_crud.delete_provider(db, provider)
