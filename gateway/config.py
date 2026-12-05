from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration, environment variables only."""

    model_config = SettingsConfigDict(env_prefix="GATEWAY_", extra="ignore")

    service_name: str = "model-gateway"
    database_url: str = "postgresql+psycopg://gateway:gateway@postgres:5432/gateway"
    redis_url: str = "redis://redis:6379/0"
    key_prefix: str = "gw"

    primary_name: str = "primary"
    primary_url: str = "http://mock-primary:9000"
    primary_model: str = "mock-vendor-a"
    backup_name: str = "backup"
    backup_url: str = "http://mock-backup:9000"
    backup_model: str = "mock-vendor-b"
    upstream_api_key: str = "sk-mock-local"

    upstream_timeout_seconds: float = 8.0
    max_attempts_per_provider: int = 3
    retry_backoff_seconds: float = 0.05
    retry_backoff_max_seconds: float = 5.0
    breaker_threshold: int = 3
    breaker_cooldown_seconds: int = 30
    first_token_timeout_seconds: float = 1.5

    quota_default_limit: int = 1000
    quota_default_window_seconds: int = 60

    mask_ttl_seconds: int = 900
    mask_enabled: bool = True

    allow_fault_injection: bool = True
    test_mode: bool = False
    auto_create_schema: bool = True

    @property
    def redis_key_prefix(self) -> str:
        return f"{self.key_prefix}:" if self.key_prefix else ""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
