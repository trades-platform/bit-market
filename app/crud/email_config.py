"""CRUD and resolution for admin-managed SMTP email configurations."""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import decrypt, encrypt, mask_secret
from app.crud.exceptions import ConflictError
from app.models.email_config import EmailConfig

# Allowed connection-security modes.
SECURITY_MODES = ("none", "starttls", "ssl")


@dataclass(frozen=True)
class SmtpConfig:
    """Decrypted, ready-to-send SMTP config for the ``email`` channel."""

    name: str
    smtp_host: str
    smtp_port: int
    smtp_username: str
    smtp_password: str
    security: str
    smtp_from: str
    recipients: tuple[str, ...] = field(default_factory=tuple)


async def _clear_defaults(session: AsyncSession, except_id: int | None = None) -> None:
    stmt = update(EmailConfig).values(is_default=False)
    if except_id is not None:
        stmt = stmt.where(EmailConfig.id != except_id)
    await session.execute(stmt)


async def _ensure_default(session: AsyncSession) -> None:
    """Guarantee that at least one config is the default when any exist, so the
    ``email`` channel always resolves a config for jobs that don't name one.
    Promotes the lowest-id config when none is currently marked default."""
    result = await session.execute(
        select(EmailConfig.id).where(EmailConfig.is_default.is_(True)).limit(1)
    )
    if result.scalar_one_or_none() is not None:
        return
    result = await session.execute(select(EmailConfig).order_by(EmailConfig.id).limit(1))
    nxt = result.scalar_one_or_none()
    if nxt is not None:
        nxt.is_default = True


async def _name_exists(session: AsyncSession, name: str, exclude_id: int | None = None) -> bool:
    stmt = select(EmailConfig.id).where(EmailConfig.name == name)
    if exclude_id is not None:
        stmt = stmt.where(EmailConfig.id != exclude_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none() is not None


async def list_email_configs(session: AsyncSession) -> list[EmailConfig]:
    result = await session.execute(select(EmailConfig).order_by(EmailConfig.id))
    return list(result.scalars().all())


async def get_email_config(session: AsyncSession, config_id: int) -> EmailConfig | None:
    result = await session.execute(
        select(EmailConfig).where(EmailConfig.id == config_id)
    )
    return result.scalar_one_or_none()


async def create_email_config(
    session: AsyncSession,
    *,
    name: str,
    smtp_host: str = "",
    smtp_port: int = 587,
    smtp_username: str = "",
    smtp_password: str = "",
    security: str = "starttls",
    smtp_from: str = "",
    recipients: list[str] | None = None,
    is_default: bool = False,
) -> EmailConfig:
    if await _name_exists(session, name):
        raise ConflictError(f"Email config '{name}' already exists")

    config = EmailConfig(
        name=name,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_username=smtp_username,
        smtp_password=encrypt(smtp_password) if smtp_password else "",
        password_hint=mask_secret(smtp_password) if smtp_password else "",
        security=security,
        smtp_from=smtp_from,
        recipients=recipients or [],
        is_default=is_default,
    )
    # First config becomes the default automatically; keep a single default.
    if is_default or not await _has_any(session):
        config.is_default = True
        await _clear_defaults(session)
    session.add(config)
    await session.commit()
    await session.refresh(config)
    return config


async def _has_any(session: AsyncSession) -> bool:
    result = await session.execute(select(EmailConfig.id).limit(1))
    return result.scalar_one_or_none() is not None


async def update_email_config(
    session: AsyncSession,
    config: EmailConfig,
    *,
    name: str | None = None,
    smtp_host: str | None = None,
    smtp_port: int | None = None,
    smtp_username: str | None = None,
    smtp_password: str | None = None,
    security: str | None = None,
    smtp_from: str | None = None,
    recipients: list[str] | None = None,
    is_default: bool | None = None,
) -> EmailConfig:
    if name is not None and name != config.name:
        if await _name_exists(session, name, exclude_id=config.id):
            raise ConflictError(f"Email config '{name}' already exists")
        config.name = name
    if smtp_host is not None:
        config.smtp_host = smtp_host
    if smtp_port is not None:
        config.smtp_port = smtp_port
    if smtp_username is not None:
        config.smtp_username = smtp_username
    # A blank/omitted password preserves the stored one; a new value replaces it.
    if smtp_password:
        config.smtp_password = encrypt(smtp_password)
        config.password_hint = mask_secret(smtp_password)
    if security is not None:
        config.security = security
    if smtp_from is not None:
        config.smtp_from = smtp_from
    if recipients is not None:
        config.recipients = recipients
    if is_default is not None:
        config.is_default = is_default

    # Keep the single-default invariant, and never leave zero defaults.
    if config.is_default:
        await _clear_defaults(session, except_id=config.id)
    else:
        await session.flush()
        await _ensure_default(session)

    await session.commit()
    await session.refresh(config)
    return config


async def set_default(session: AsyncSession, config: EmailConfig) -> EmailConfig:
    await _clear_defaults(session, except_id=config.id)
    config.is_default = True
    await session.commit()
    await session.refresh(config)
    return config


async def delete_email_config(session: AsyncSession, config: EmailConfig) -> None:
    was_default = config.is_default
    await session.delete(config)
    await session.flush()
    # If the default was removed, promote the next remaining config so email
    # delivery keeps working without manual intervention.
    if was_default:
        await _ensure_default(session)
    await session.commit()


def to_smtp_config(config: EmailConfig) -> SmtpConfig:
    """Build a decrypted, ready-to-send config from a stored row."""
    return SmtpConfig(
        name=config.name,
        smtp_host=config.smtp_host,
        smtp_port=config.smtp_port,
        smtp_username=config.smtp_username,
        smtp_password=decrypt(config.smtp_password) if config.smtp_password else "",
        security=config.security,
        smtp_from=config.smtp_from,
        recipients=tuple(config.recipients or ()),
    )


async def resolve_smtp_config(
    session: AsyncSession, name: str | None = None
) -> SmtpConfig | None:
    """Resolve the SMTP config the ``email`` channel should use.

    With ``name`` the matching config is used; otherwise the ``is_default`` row
    is used. Returns ``None`` when no matching config exists."""
    if name:
        result = await session.execute(
            select(EmailConfig).where(EmailConfig.name == name)
        )
    else:
        result = await session.execute(
            select(EmailConfig).where(EmailConfig.is_default.is_(True))
        )
    config = result.scalar_one_or_none()
    if config is None:
        return None
    return to_smtp_config(config)
