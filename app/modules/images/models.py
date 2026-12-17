"""Image metadata (SRS 8.7). Binary data never goes in PostgreSQL.

product_images        : one row per (product, provider image URL). Provider URL = source of truth.
image_cache_entries   : one row per optimized file in the cache. Keyed by a content-addressed
                        hash, so identical source images across products share files (no duplicates).
"""

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin


def _enum(e: type[enum.Enum], name: str) -> Enum:
    return Enum(e, name=name, values_callable=lambda x: [m.value for m in x])


class QualityStatus(enum.StrEnum):
    """SRS 8.4 statuses."""

    PROCESSING = "processing"  # not inspected yet
    APPROVED = "approved"
    LOW_RESOLUTION = "low_resolution"
    BLURRY = "blurry"
    INVALID = "invalid"  # corrupt, unsupported format, too large, bad aspect ratio
    INACCESSIBLE = "inaccessible"  # download failed / blocked / 4xx-5xx
    PROCESSING_FAILED = "processing_failed"  # unexpected error on our side


# Statuses that need an admin (the dashboard's "Broken images" count uses the same set).
BROKEN_QUALITY = (QualityStatus.INVALID, QualityStatus.INACCESSIBLE, QualityStatus.PROCESSING_FAILED)


class ProcessingStatus(enum.StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"


class ProductImage(TimestampMixin, Base):
    __tablename__ = "product_images"
    __table_args__ = (
        UniqueConstraint("product_id", "provider_image_url"),
        Index("ix_product_images_product_order", "product_id", "is_active", "sort_order"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"))
    provider_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("providers.id", ondelete="SET NULL"))
    provider_image_url: Mapped[str] = mapped_column(String(2048))
    # A larger version found for a low-res/blurry image (fetched instead of the original).
    upgraded_url: Mapped[str | None] = mapped_column(String(2048))
    upgrade_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Source validation (conditional re-download)
    source_etag: Mapped[str | None] = mapped_column(String(255))
    source_last_modified: Mapped[str | None] = mapped_column(String(100))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Original image facts
    original_width: Mapped[int | None] = mapped_column(Integer)
    original_height: Mapped[int | None] = mapped_column(Integer)
    original_format: Mapped[str | None] = mapped_column(String(10))
    original_file_size: Mapped[int | None] = mapped_column(Integer)
    content_hash: Mapped[str | None] = mapped_column(String(64), index=True)  # sha256 of source bytes
    perceptual_hash: Mapped[str | None] = mapped_column(String(16))  # 64-bit dHash, hex
    sharpness: Mapped[float | None] = mapped_column(Float)
    has_alpha: Mapped[bool | None] = mapped_column(Boolean)

    quality_status: Mapped[QualityStatus] = mapped_column(
        _enum(QualityStatus, "image_quality_status"), default=QualityStatus.PROCESSING, index=True
    )
    processing_status: Mapped[ProcessingStatus] = mapped_column(
        _enum(ProcessingStatus, "image_processing_status"), default=ProcessingStatus.PENDING, index=True
    )
    error_message: Mapped[str | None] = mapped_column(Text)
    # Near-identical to another image of the same product (hidden from customers).
    duplicate_of_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("product_images.id", ondelete="SET NULL")
    )

    # Variant name -> {"width":..,"height":..}: which variants the original supports.
    available_variants: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)

    # Presentation (admin-controlled; sync never reorders existing images)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    alt_text: Mapped[str | None] = mapped_column(String(300))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)  # False: no longer listed by provider

    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ImageCacheEntry(Base):
    __tablename__ = "image_cache_entries"
    __table_args__ = (Index("ix_image_cache_entries_lru", "last_accessed_at"),)

    # sha256(content_hash, variant, size, quality, format) -> also the storage key.
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    variant: Mapped[str] = mapped_column(String(32))
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_accessed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
