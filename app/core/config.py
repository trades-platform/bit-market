from functools import lru_cache
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    app_name: str = "bit-market"
    app_env: str = "development"
    debug: bool = True
    log_level: str = "INFO"
    # File logging. Set log_file to "" to disable writing logs to a file.
    log_file: str = "data/app.log"
    log_file_max_bytes: int = 10_485_760  # 10 MiB per file before rotation
    log_file_backup_count: int = 5
    # Third-party loggers forced to WARNING so debug runs stay readable.
    quiet_loggers: list[str] = ["aiosqlite", "httpx", "httpcore"]
    # Request paths that skip the per-request http.request timing line (still
    # get a request_id). Useful for high-frequency probes like health checks.
    timing_excluded_paths: list[str] = ["/api/v1/health"]
    cors_origins: list[str] = ["*"]
    api_prefix: str = "/api/v1"
    database_url: str = "sqlite+aiosqlite:///./data/bit-market.db"
    jwt_secret: str = "change-me-to-a-random-secret"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24 * 365
    refresh_token_expire_days: int = 7
    # Symmetric secret used to encrypt provider API keys at rest.
    encryption_key: str = "change-me-to-a-random-encryption-secret"
    # Market data (core-data tickflow backend)
    tickflow_api_key: str = ""
    tickflow_base_url: str = ""
    # SMTP for the scheduler's `email` notification channel. Leave smtp_host
    # empty to disable email delivery (the channel then skips with a clear error).
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    smtp_from: str = ""
    # Default recipients for alert emails when a job does not override them.
    alert_email_to: list[str] = []
    # Frontend static files directory.  Empty = auto-detect frontend/dist.
    static_dir: str = ""
    # Worker processes in EACH web process's K-line image render pool. Every web
    # worker (uvicorn/gunicorn --workers) gets its own pool, so the total number
    # of matplotlib render processes is web_workers * kline_render_workers. Keep
    # this small when running many web workers. 0 = auto (min(4, cpu count)).
    kline_render_workers: int = 0

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @model_validator(mode="after")
    def validate_jwt_secret(self) -> "Settings":
        if self.is_production and self.jwt_secret == "change-me-to-a-random-secret":
            raise ValueError("JWT_SECRET must be set in production")
        return self

    @model_validator(mode="after")
    def validate_encryption_key(self) -> "Settings":
        if self.is_production and self.encryption_key == "change-me-to-a-random-encryption-secret":
            raise ValueError("ENCRYPTION_KEY must be set in production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
