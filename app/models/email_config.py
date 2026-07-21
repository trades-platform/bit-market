from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class EmailConfig(Base):
    """An admin-managed SMTP configuration for the ``email`` alert channel.

    Multiple configurations may coexist (e.g. different mailboxes/servers); a
    scheduled job's ``email`` channel uses the one named in its
    ``params["email_config"]`` when present, otherwise the ``is_default`` row.
    ``smtp_password`` stores ciphertext (see ``app.core.crypto``);
    ``password_hint`` is a non-secret masked tail shown in the UI so the
    plaintext password is never returned.
    """

    __tablename__ = "email_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    smtp_host: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    smtp_port: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("587")
    )
    smtp_username: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # Encrypted at rest; never returned to clients in plaintext.
    smtp_password: Mapped[str] = mapped_column(Text, nullable=False, default="")
    password_hint: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    # Connection security: "none" (plain), "starttls" (upgrade on 587), or
    # "ssl" (implicit TLS from connect, typically port 465).
    security: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'starttls'")
    )
    smtp_from: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # Default recipients (multiple allowed) when a job does not override them
    # via ``params["email_to"]``.
    recipients: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
