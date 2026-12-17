"""Effective image settings = env defaults overlaid with admin overrides from `system_settings`."""

from typing import Any

from pydantic import BaseModel, Field, field_validator
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.system.models import SystemSetting

SETTINGS_KEY = "images"

DEFAULT_PROFILES: dict[str, int] = {
    "thumbnail": 150,
    "small": 300,
    "medium": 500,
    "large": 800,
    "detail": 1200,
    "zoom": 1600,
}


class ImageSettings(BaseModel):
    webp_quality: int = Field(ge=1, le=100)
    avif_enabled: bool = True
    enhance_enabled: bool = True  # AI 2x upscaling of low-resolution photos (images/enhance.py)
    avif_quality: int = Field(default=55, ge=1, le=100)  # AVIF's scale: ~55 looks like WebP 85
    cache_ttl_days: int = Field(ge=1, le=365)
    cache_max_gb: float = Field(gt=0, le=1000)
    max_input_mb: int = Field(ge=1, le=100)
    max_dimension_px: int = Field(ge=100, le=20000)
    min_dimension_px: int = Field(ge=1, le=5000)
    blur_threshold: float = Field(ge=0)
    # Max box size per variant name. Variants are never upscaled.
    profiles: dict[str, int] = Field(default_factory=lambda: dict(DEFAULT_PROFILES))
    # Generated at ingest (listings need them). Others are generated on first request.
    eager_variants: list[str] = Field(default_factory=lambda: ["small", "medium"])

    @field_validator("profiles")
    @classmethod
    def _profiles(cls, v: dict[str, int]) -> dict[str, int]:
        if not v:
            raise ValueError("at least one profile required")
        for name, size in v.items():
            if not name.isidentifier() or not 16 <= size <= 6000:
                raise ValueError(f"invalid profile {name}={size}")
        return dict(sorted(v.items(), key=lambda kv: kv[1]))

    @property
    def max_input_bytes(self) -> int:
        return self.max_input_mb * 1024 * 1024

    @property
    def cache_max_bytes(self) -> int:
        return int(self.cache_max_gb * 1024**3)


class ImageSettingsUpdate(BaseModel):
    webp_quality: int | None = Field(default=None, ge=1, le=100)
    avif_enabled: bool | None = None
    enhance_enabled: bool | None = None
    avif_quality: int | None = Field(default=None, ge=1, le=100)
    cache_ttl_days: int | None = Field(default=None, ge=1, le=365)
    cache_max_gb: float | None = Field(default=None, gt=0, le=1000)
    max_input_mb: int | None = Field(default=None, ge=1, le=100)
    max_dimension_px: int | None = Field(default=None, ge=100, le=20000)
    min_dimension_px: int | None = Field(default=None, ge=1, le=5000)
    blur_threshold: float | None = Field(default=None, ge=0)
    profiles: dict[str, int] | None = None
    eager_variants: list[str] | None = None


def env_defaults() -> dict[str, Any]:
    s = get_settings()
    return {
        "webp_quality": s.image_webp_quality,
        "cache_ttl_days": s.image_cache_ttl_days,
        "cache_max_gb": s.image_cache_max_gb,
        "max_input_mb": s.image_max_input_mb,
        "max_dimension_px": s.image_max_dimension_px,
        "min_dimension_px": s.image_min_dimension_px,
        "blur_threshold": s.image_blur_threshold,
    }


async def load_image_settings(session: AsyncSession) -> ImageSettings:
    row = await session.get(SystemSetting, SETTINGS_KEY)
    return ImageSettings.model_validate({**env_defaults(), **(row.value if row else {})})


async def update_image_settings(session: AsyncSession, data: ImageSettingsUpdate) -> ImageSettings:
    row = await session.get(SystemSetting, SETTINGS_KEY)
    overrides = {**(row.value if row else {}), **data.model_dump(exclude_unset=True, exclude_none=True)}
    effective = ImageSettings.model_validate({**env_defaults(), **overrides})  # validates the combination
    unknown = set(effective.eager_variants) - set(effective.profiles)
    if unknown:
        raise ValueError(f"eager_variants not in profiles: {sorted(unknown)}")
    stmt = insert(SystemSetting).values(key=SETTINGS_KEY, value=overrides)
    await session.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={"value": overrides}))
    return effective
