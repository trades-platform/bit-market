"""CRUD and resolution for admin-managed LLM provider presets."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import decrypt, encrypt, mask_secret
from app.crud.exceptions import ConflictError, ValidationError
from app.models.llm_provider import LlmProvider


@dataclass(frozen=True)
class ResolvedProvider:
    """Decrypted, ready-to-use provider config for downstream AI consumers."""

    id: int
    name: str
    type: str
    protocol: str
    base_url: str
    api_key: str
    model: str
    temperature: float
    system_prompt: str


async def _clear_defaults(session: AsyncSession, except_id: int | None = None) -> None:
    stmt = update(LlmProvider).values(is_default=False)
    if except_id is not None:
        stmt = stmt.where(LlmProvider.id != except_id)
    await session.execute(stmt)


async def _name_exists(session: AsyncSession, name: str, exclude_id: int | None = None) -> bool:
    stmt = select(LlmProvider.id).where(LlmProvider.name == name)
    if exclude_id is not None:
        stmt = stmt.where(LlmProvider.id != exclude_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none() is not None


async def create_provider(
    session: AsyncSession,
    *,
    name: str,
    type: str,
    base_url: str,
    api_key: str,
    model: str,
    protocol: str = "openai",
    temperature: float = 0.7,
    system_prompt: str = "",
    is_default: bool = False,
    enabled: bool = True,
) -> LlmProvider:
    if await _name_exists(session, name):
        raise ConflictError(f"Provider preset '{name}' already exists")

    provider = LlmProvider(
        name=name,
        type=type,
        protocol=protocol,
        base_url=base_url,
        api_key=encrypt(api_key),
        key_hint=mask_secret(api_key),
        model=model,
        temperature=temperature,
        system_prompt=system_prompt,
        is_default=is_default,
        enabled=enabled,
    )
    # A disabled preset must not remain the default.
    if is_default and enabled:
        await _clear_defaults(session)
    else:
        provider.is_default = False
    session.add(provider)
    await session.commit()
    await session.refresh(provider)
    return provider


async def list_providers(session: AsyncSession) -> list[LlmProvider]:
    result = await session.execute(select(LlmProvider).order_by(LlmProvider.id))
    return list(result.scalars().all())


async def get_provider(session: AsyncSession, provider_id: int) -> LlmProvider | None:
    result = await session.execute(
        select(LlmProvider).where(LlmProvider.id == provider_id)
    )
    return result.scalar_one_or_none()


async def update_provider(
    session: AsyncSession,
    provider: LlmProvider,
    *,
    name: str | None = None,
    type: str | None = None,
    protocol: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
    system_prompt: str | None = None,
    is_default: bool | None = None,
    enabled: bool | None = None,
) -> LlmProvider:
    if name is not None and name != provider.name:
        if await _name_exists(session, name, exclude_id=provider.id):
            raise ConflictError(f"Provider preset '{name}' already exists")
        provider.name = name
    if type is not None:
        provider.type = type
    if protocol is not None:
        provider.protocol = protocol
    if base_url is not None:
        provider.base_url = base_url
    # A blank/omitted api_key preserves the stored key; a new value replaces it.
    if api_key:
        provider.api_key = encrypt(api_key)
        provider.key_hint = mask_secret(api_key)
    if model is not None:
        provider.model = model
    if temperature is not None:
        provider.temperature = temperature
    if system_prompt is not None:
        provider.system_prompt = system_prompt
    if enabled is not None:
        provider.enabled = enabled
    if is_default is not None:
        provider.is_default = is_default

    # Keep the single-default invariant; a disabled preset can never be default.
    if not provider.enabled:
        provider.is_default = False
    if provider.is_default:
        await _clear_defaults(session, except_id=provider.id)

    await session.commit()
    await session.refresh(provider)
    return provider


async def set_default(session: AsyncSession, provider: LlmProvider) -> LlmProvider:
    if not provider.enabled:
        raise ValidationError("Cannot set a disabled preset as default")
    await _clear_defaults(session, except_id=provider.id)
    provider.is_default = True
    await session.commit()
    await session.refresh(provider)
    return provider


async def delete_provider(session: AsyncSession, provider: LlmProvider) -> None:
    await session.delete(provider)
    await session.commit()


async def resolve_provider(
    session: AsyncSession, provider_id: int | None = None
) -> ResolvedProvider:
    """Resolve the provider a consumer should use.

    With ``provider_id`` the matching enabled preset is used; otherwise the
    enabled default preset is used. Raises ``ValidationError`` when no usable
    preset exists.
    """
    if provider_id is not None:
        provider = await get_provider(session, provider_id)
        if provider is None or not provider.enabled:
            raise ValidationError("Selected LLM provider is unavailable")
    else:
        result = await session.execute(
            select(LlmProvider).where(
                LlmProvider.is_default.is_(True), LlmProvider.enabled.is_(True)
            )
        )
        provider = result.scalar_one_or_none()
        if provider is None:
            raise ValidationError("No usable LLM provider is configured")

    return ResolvedProvider(
        id=provider.id,
        name=provider.name,
        type=provider.type,
        protocol=provider.protocol,
        base_url=provider.base_url,
        api_key=decrypt(provider.api_key),
        model=provider.model,
        temperature=provider.temperature,
        system_prompt=provider.system_prompt,
    )
