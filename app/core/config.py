"""Application settings, loaded from environment variables / .env."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, PostgresDsn, RedisDsn, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # App
    app_name: str = "Bazarify Marketplace API"
    app_env: Literal["local", "test", "staging", "production"] = "local"
    debug: bool = False
    api_v1_prefix: str = "/api/v1"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])
    # Public base URL of this API, e.g. https://api.bazarify.app. Used for URLs the API hands out
    # (images, download links): the website and portal live on other domains, so relative paths
    # would resolve against the wrong host. Empty = relative URLs (local development).
    public_api_url: str = ""
    # Backups written by the `backup` service (mounted read/write into the API for downloads).
    backups_dir: str = "./var/backups"

    # Security
    secret_key: SecretStr
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 30
    # Fernet key used to encrypt provider credentials at rest.
    credentials_encryption_key: SecretStr | None = None
    # Orio OMS marketplace API: one token for the whole vendor directory and every imported
    # Orio vendor. Set it here (not in the portal); changing it needs only an API/worker restart.
    orio_api_token: SecretStr | None = None
    orio_api_base_url: str = "https://oms.getorio.com/api/marketplace"
    # Orio order API (POST create_order). Off until tried against a real vendor:
    # while off, checkout skips Orio offers exactly as before.
    orio_orders_enabled: bool = False
    # OMS cities (destination_city_id) come from Orio's cities API, cached for a few hours.
    orio_cities_url: str = "https://apis.orio.digital/api/v2/cities"
    orio_cities_token: SecretStr | None = None
    orio_cities_body: dict[str, int | str] = Field(
        default_factory=lambda: dict[str, int | str](acno="OR-00009", user_id=38, country_id=1)
    )
    # Overrides on top of that list (checkout city name, case-insensitive -> city id).
    orio_city_ids: dict[str, int] = Field(default_factory=dict)
    # Checkout city list when Orio's cities API is unreachable (or not configured).
    checkout_fallback_cities: list[str] = Field(
        default_factory=lambda: [
            "Karachi", "Lahore", "Islamabad", "Rawalpindi", "Faisalabad",
            "Multan", "Peshawar", "Quetta", "Hyderabad", "Sialkot",
        ]
    )  # fmt: skip

    # Infrastructure
    database_url: PostgresDsn
    # Per API worker process. Budget: WEB_CONCURRENCY x (pool + overflow) + Celery concurrency
    # + a few for beat/backup/migrations must stay below Postgres max_connections (200 in compose).
    db_pool_size: int = 10
    db_max_overflow: int = 10
    redis_url: RedisDsn
    opensearch_url: str = "http://localhost:9200"
    # Alias name prefix; versioned indices are "<prefix>-products-<timestamp>" behind the alias.
    opensearch_index_prefix: str = "bazarify"
    opensearch_timeout_s: float = 5.0

    # Duplicate detection (SRS 6)
    match_auto_threshold: float = Field(default=0.9, ge=0, le=1)
    match_review_threshold: float = Field(default=0.6, ge=0, le=1)

    # Monitoring (SRS 21)
    app_version: str = "dev"  # set by the deploy (e.g. git SHA) to tag errors with a release
    disk_warn_pct: float = Field(default=80, gt=0, le=100)
    disk_critical_pct: float = Field(default=90, gt=0, le=100)

    # Email. "console" logs emails (development); "smtp" sends them (any provider: Gmail/Zoho/
    # Brevo/SES SMTP...). FRONTEND_URL builds links in emails (reset password, order tracking).
    email_backend: Literal["console", "smtp"] = "console"
    email_from: str = "Bazarify <no-reply@bazarify.app>"
    smtp_host: str = "localhost"
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_starttls: bool = True  # port 587; use smtp_ssl for port 465
    smtp_ssl: bool = False
    frontend_url: str = "https://bazarify.app"
    portal_url: str = "https://portal.bazarify.app"  # staff password-reset links go here
    revalidate_secret: SecretStr | None = None

    # "Continue with Google": the OAuth client id(s) of the website (comma-separated for several,
    # e.g. production + localhost). Unset = the endpoint answers 503. Public value, not a secret.
    google_client_ids: str = ""

    # Data retention in days per table (0 = keep forever, the default). The business decides the
    # values; app/modules/system/retention.py enforces safe minimums.
    retention_product_events_days: int = Field(default=0, ge=0)
    retention_search_events_days: int = Field(default=0, ge=0)
    retention_audit_logs_days: int = Field(default=0, ge=0)
    retention_sync_logs_days: int = Field(default=0, ge=0)
    retention_price_history_days: int = Field(default=0, ge=0)
    retention_ranking_history_days: int = Field(default=0, ge=0)
    retention_vendor_api_logs_days: int = Field(default=0, ge=0)

    # Request rate limits (Redis). Only ever disabled in the test suite.
    rate_limits_enabled: bool = True

    # Reviews (SRS 10)
    # True: every review waits for a moderator. False: clean reviews publish immediately and
    # only auto-flagged ones (links, blocked words, shouting...) wait.
    reviews_require_moderation: bool = False
    reviews_report_threshold: int = 3  # open reports that send an approved review back to pending
    reviews_bayes_prior_weight: int = 10  # "C" in the Bayesian average
    reviews_blocked_words: list[str] = Field(default_factory=list)
    reviews_max_images: int = 5
    reviews_image_max_mb: int = 8
    review_images_dir: str = "./var/review-images"  # persistent (user content, not a cache)

    # Home page banners uploaded from the portal (persistent, back these up).
    banner_images_dir: str = "./var/banner-images"
    banner_image_max_mb: int = 10

    # `make seed` bootstrap admin (local/dev only; leave unset in production).
    seed_admin_email: str | None = None
    seed_admin_password: SecretStr | None = None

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
    image_enhance_enabled: bool = True
    image_enhance_model_path: str = "models/EDSR_x2.pb"
    # Only for local development against http:// test servers. Never enable in production.
    image_allow_http: bool = False
    image_allow_private_ips: bool = False

    @model_validator(mode="after")
    def _production_secrets(self) -> "Settings":
        """A guessable signing key lets anyone forge admin tokens: refuse to start with one."""
        if self.app_env == "production":
            key = self.secret_key.get_secret_value()
            if len(key) < 32 or key.lower().startswith(("change-me", "changeme", "secret")):
                raise ValueError("SECRET_KEY must be a random value of at least 32 characters in production")
        return self

    def api_url(self, path: str) -> str:
        """Absolute public URL for an API path ("/api/v1/...")."""
        return f"{self.public_api_url.rstrip('/')}{path}"

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
