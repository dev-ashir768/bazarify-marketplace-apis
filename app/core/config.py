"""Application settings, loaded from environment variables / .env."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, PostgresDsn, RedisDsn, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # App
    app_name: str = "Bazarify Marketplace API"
    app_env: Literal["local", "test", "staging", "production"] = "local"
    debug: bool = False
    api_v1_prefix: str = "/api/v1"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])

    # Security
    secret_key: SecretStr
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 30
    # Fernet key used to encrypt provider credentials at rest.
    credentials_encryption_key: SecretStr | None = None

    # Infrastructure
    database_url: PostgresDsn
    db_pool_size: int = 10
    db_max_overflow: int = 20
    redis_url: RedisDsn
    opensearch_url: str = "http://localhost:9200"
    # Alias name prefix; versioned indices are "<prefix>-products-<timestamp>" behind the alias.
    opensearch_index_prefix: str = "bazarify"
    opensearch_timeout_s: float = 5.0

    # Duplicate detection (SRS 6)
    match_auto_threshold: float = Field(default=0.9, ge=0, le=1)
    match_review_threshold: float = Field(default=0.6, ge=0, le=1)

    # Images (SRS 8). These are defaults; admins override the tunables at runtime
    # (see app/modules/images/settings.py). Infrastructure-only values stay env-only.
    image_cache_dir: str = "./var/image-cache"
    image_cache_max_gb: float = 5
    image_cache_ttl_days: int = 7
    image_webp_quality: int = Field(default=85, ge=1, le=100)
    image_max_input_mb: int = 20
    image_max_dimension_px: int = 8000
    image_min_dimension_px: int = 300  # below this (longest side) -> low_resolution
    image_blur_threshold: float = 25.0  # Laplacian variance below this -> blurry
    image_download_timeout_s: float = 20.0
    # Only for local development against http:// test servers. Never enable in production.
    image_allow_http: bool = False
    image_allow_private_ips: bool = False

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
