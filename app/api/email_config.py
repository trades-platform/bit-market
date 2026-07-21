"""Admin-managed SMTP email configuration endpoints for the ``email`` channel."""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.crud import email_config as config_crud
from app.crud.email_config import to_smtp_config
from app.crud.exceptions import ConflictError
from app.models.email_config import EmailConfig
from app.models.user import User
from app.services.scheduler.channels.email import send_email

router = APIRouter(prefix="/email-configs", tags=["email-configs"])

Security = Literal["none", "starttls", "ssl"]


def _clean_recipients(value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    cleaned: list[str] = []
    for raw in value:
        addr = raw.strip()
        if not addr:
            continue
        if "@" not in addr:
            raise ValueError(f"invalid email address: {addr}")
        cleaned.append(addr)
    return cleaned


class EmailConfigCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    smtp_host: str = Field(default="", max_length=255)
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str = Field(default="", max_length=255)
    smtp_password: str = ""
    security: Security = "starttls"
    smtp_from: str = Field(default="", max_length=255)
    recipients: list[str] = Field(default_factory=list)
    is_default: bool = False

    @field_validator("recipients")
    @classmethod
    def _recipients(cls, value: list[str]) -> list[str]:
        return _clean_recipients(value) or []


class EmailConfigUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    smtp_host: str | None = Field(default=None, max_length=255)
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_username: str | None = Field(default=None, max_length=255)
    # Omit or leave blank to keep the stored password; supply a value to replace it.
    smtp_password: str | None = None
    security: Security | None = None
    smtp_from: str | None = Field(default=None, max_length=255)
    recipients: list[str] | None = None
    is_default: bool | None = None

    @field_validator("recipients")
    @classmethod
    def _recipients(cls, value: list[str] | None) -> list[str] | None:
        return _clean_recipients(value)


class EmailConfigResponse(BaseModel):
    id: int
    name: str
    smtp_host: str
    smtp_port: int
    smtp_username: str
    # Masked tail of the stored password; the plaintext is never returned.
    password_hint: str
    security: str
    smtp_from: str
    recipients: list[str]
    is_default: bool
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}


class EmailTestRequest(BaseModel):
    # Optional override recipient; when omitted the config's default recipients
    # are used. The test sends with the *saved* config.
    to: str | None = Field(default=None, max_length=255)

    @field_validator("to")
    @classmethod
    def _valid_to(cls, value: str | None) -> str | None:
        if value is None:
            return None
        addr = value.strip()
        if not addr:
            return None
        if "@" not in addr:
            raise ValueError("invalid email address")
        return addr


class EmailTestResponse(BaseModel):
    ok: bool
    message: str


async def _get_or_404(session: AsyncSession, config_id: int) -> EmailConfig:
    config = await config_crud.get_email_config(session, config_id)
    if config is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Email config not found")
    return config


@router.get("", response_model=list[EmailConfigResponse])
async def list_email_configs(
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> list[EmailConfig]:
    return await config_crud.list_email_configs(session)


@router.post(
    "",
    response_model=EmailConfigResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_write)],
)
async def create_email_config(
    payload: EmailConfigCreate,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> EmailConfig:
    try:
        return await config_crud.create_email_config(session, **payload.model_dump())
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.put(
    "/{config_id}",
    response_model=EmailConfigResponse,
    dependencies=[Depends(require_write)],
)
async def update_email_config(
    config_id: int,
    payload: EmailConfigUpdate,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> EmailConfig:
    config = await _get_or_404(session, config_id)
    try:
        return await config_crud.update_email_config(
            session, config, **payload.model_dump(exclude_unset=True)
        )
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.post(
    "/{config_id}/default",
    response_model=EmailConfigResponse,
    dependencies=[Depends(require_write)],
)
async def set_default_email_config(
    config_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> EmailConfig:
    config = await _get_or_404(session, config_id)
    return await config_crud.set_default(session, config)


@router.delete(
    "/{config_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_write)],
)
async def delete_email_config(
    config_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> None:
    config = await _get_or_404(session, config_id)
    await config_crud.delete_email_config(session, config)


@router.post(
    "/{config_id}/test",
    response_model=EmailTestResponse,
    dependencies=[Depends(require_write)],
)
async def test_email_config(
    config_id: int,
    payload: EmailTestRequest,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> EmailTestResponse:
    """Send a test email using this saved config to verify connectivity.

    Save any changes first — this uses the stored settings, not an unsaved form.
    """
    config = await _get_or_404(session, config_id)
    smtp = to_smtp_config(config)
    if not smtp.smtp_host:
        return EmailTestResponse(ok=False, message="未配置 SMTP 主机，无法发送")
    recipients = [payload.to] if payload.to else list(smtp.recipients)
    if not recipients:
        return EmailTestResponse(
            ok=False, message="没有可用收件人，请先配置默认收件人或填写测试收件人"
        )
    try:
        await send_email(
            smtp,
            recipients,
            "[bit-market] 邮件通道测试",
            "这是一封来自 bit-market 的测试邮件，用于验证 SMTP 配置连通性。",
        )
    except Exception as exc:  # noqa: BLE001 - surface any SMTP error to the admin
        return EmailTestResponse(ok=False, message=f"发送失败：{exc}")
    return EmailTestResponse(ok=True, message=f"已发送测试邮件至 {', '.join(recipients)}")
