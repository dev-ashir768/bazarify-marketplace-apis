import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import get_settings
from app.modules.images.models import ProcessingStatus, ProductImage, QualityStatus


def media_url(image_id: uuid.UUID, variant: str) -> str:
    """Public image URL (absolute when PUBLIC_API_URL is set). Internal paths are never exposed."""
    s = get_settings()
    return s.api_url(f"{s.api_v1_prefix}/media/{image_id}/{variant}")


class ImageOut(BaseModel):
    """Customer-facing image: responsive URLs + intrinsic size (prevents layout shift)."""

    id: uuid.UUID
    alt: str | None
    width: int | None
    height: int | None
    urls: dict[str, str]  # variant -> URL, for <img srcset>

    @classmethod
    def build(
        cls, img: ProductImage, profiles: dict[str, int], fallback_alt: str | None = None
    ) -> "ImageOut":
        names = list(img.available_variants) or list(profiles)  # not processed yet -> all (redirect/fallback)
        return cls(
            id=img.id,
            alt=img.alt_text or fallback_alt,
            width=img.original_width,
            height=img.original_height,
            urls={n: media_url(img.id, n) for n in names},
        )


class ImageMetadataOut(BaseModel):
    id: uuid.UUID
    product_id: uuid.UUID
    width: int | None
    height: int | None
    format: str | None
    quality_status: QualityStatus
    variants: dict[str, dict[str, Any]]


class ImageAdminOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    product_id: uuid.UUID
    provider_id: uuid.UUID | None
    provider_image_url: str
    upgraded_url: str | None
    original_width: int | None
    original_height: int | None
    original_format: str | None
    original_file_size: int | None
    content_hash: str | None
    sharpness: float | None
    has_alpha: bool | None
    quality_status: QualityStatus
    processing_status: ProcessingStatus
    error_message: str | None
    duplicate_of_id: uuid.UUID | None
    available_variants: dict[str, Any]
    sort_order: int
    is_primary: bool
    alt_text: str | None
    is_active: bool
    last_checked_at: datetime | None
    last_accessed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ImageAdminUpdate(BaseModel):
    alt_text: str | None = Field(default=None, max_length=300)
    is_primary: bool | None = None


class ImageOrderIn(BaseModel):
    image_ids: list[uuid.UUID] = Field(min_length=1)


class CacheCleanupIn(BaseModel):
    clear_all: bool = False


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int
