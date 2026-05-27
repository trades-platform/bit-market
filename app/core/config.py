from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    app_name: str = "bit-market"
    app_env: str = "development"
    debug: bool = True
    log_level: str = "INFO"
    cors_origins: list[str] = ["*"]
    api_prefix: str = "/api/v1"

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
