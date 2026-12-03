"""Canonical catalog (SRS 6).

products          : one row per real-world product, marketplace-owned
product_variants  : sellable variations (size/color) of a product
product_offers    : a provider selling a variant: price, stock, external ids
                    (this is the provider -> canonical mapping table)
match_candidates  : uncertain duplicate matches waiting for admin review
"""

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base, TimestampMixin
from app.modules.providers.normalized import StockStatus


def _enum(e: type[enum.Enum], name: str) -> Enum:
    return Enum(e, name=name, values_callable=lambda x: [m.value for m in x])


class ProductStatus(enum.StrEnum):
    ACTIVE = "active"  # has at least one active offer
    INACTIVE = "inactive"  # no active offers right now
    HIDDEN = "hidden"  # hidden by admin
    MERGED = "merged"  # merged into another product (see merged_into_id)


class MatchStatus(enum.StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


# Product fields an admin can override. Once overridden, sync never touches them again.
LOCKABLE_FIELDS = frozenset(
    {"title", "description", "brand_id", "category_id", "attributes", "specifications", "weight_grams"}
)


class Brand(TimestampMixin, Base):
    __tablename__ = "brands"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(150))
    slug: Mapped[str] = mapped_column(String(160), unique=True)


class Category(TimestampMixin, Base):
    __tablename__ = "categories"
    __table_args__ = (UniqueConstraint("parent_id", "slug"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("categories.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(150))
    slug: Mapped[str] = mapped_column(String(160))
    # Full slug path, e.g. "electronics/audio" -> unique, used for lookups and URLs.
    path: Mapped[str] = mapped_column(String(1000), unique=True)


class Product(TimestampMixin, Base):
    __tablename__ = "products"
    __table_args__ = (
        # pg_trgm fuzzy title search, used by duplicate detection.
        Index(
            "ix_products_title_trgm",
            "title",
            postgresql_using="gin",
            postgresql_ops={"title": "gin_trgm_ops"},
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(320), unique=True)
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str | None] = mapped_column(Text)
    brand_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("brands.id", ondelete="SET NULL"), index=True
    )
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("categories.id", ondelete="SET NULL"), index=True
    )
    attributes: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    specifications: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    weight_grams: Mapped[int | None] = mapped_column(Integer)
    dimensions_cm: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    status: Mapped[ProductStatus] = mapped_column(
        _enum(ProductStatus, "product_status"), default=ProductStatus.ACTIVE, index=True
    )
    merged_into_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"))

    # Which provider's data feeds the content fields (first provider to list it).
    content_provider_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("providers.id", ondelete="SET NULL")
    )
    # Admin-overridden fields; sync never writes these (SRS 5: never overwrite marketplace-owned fields).
    locked_fields: Mapped[list[str]] = mapped_column(JSONB, default=list)

    # Denormalised from active offers, refreshed by the normalizer (fast listing + search indexing).
    min_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), index=True)
    max_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str | None] = mapped_column(String(3))
    in_stock: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    offer_count: Mapped[int] = mapped_column(Integer, default=0)

    variants: Mapped[list["ProductVariant"]] = relationship(
        back_populates="product", lazy="selectin", order_by="ProductVariant.position"
    )


class ProductVariant(TimestampMixin, Base):
    __tablename__ = "product_variants"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    title: Mapped[str | None] = mapped_column(String(300))
    sku: Mapped[str | None] = mapped_column(String(100), index=True)
    barcode: Mapped[str | None] = mapped_column(String(64), index=True)
    options: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    position: Mapped[int] = mapped_column(Integer, default=0)

    product: Mapped[Product] = relationship(back_populates="variants")


class ProductOffer(TimestampMixin, Base):
    __tablename__ = "product_offers"
    __table_args__ = (
        UniqueConstraint("provider_id", "external_product_id", "external_variant_id"),
        Index("ix_product_offers_variant_active", "variant_id", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    provider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("providers.id", ondelete="CASCADE"))
    variant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("product_variants.id", ondelete="CASCADE"))
    raw_product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("provider_raw_products.id", ondelete="CASCADE"), index=True
    )
    external_product_id: Mapped[str] = mapped_column(String(255))
    external_variant_id: Mapped[str] = mapped_column(String(255), default="")
    provider_sku: Mapped[str | None] = mapped_column(String(100))
    store_external_id: Mapped[str | None] = mapped_column(String(255))
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("stores.id", ondelete="SET NULL"), index=True
    )
    # Off because its store is hidden/closed (restored when the store is active again).
    store_blocked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    compare_at_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3), default="PKR")
    stock_quantity: Mapped[int | None] = mapped_column(Integer)
    stock_status: Mapped[StockStatus] = mapped_column(_enum(StockStatus, "stock_status"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # Provider image URLs as last seen (Phase 4 turns these into product_images).
    image_urls: Mapped[list[str]] = mapped_column(JSONB, default=list)

    price_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    inventory_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MatchCandidate(Base):
    """Uncertain duplicate: `offer` (currently on its own new product) may be the same item as
    `target_variant`. Approving moves the offer onto the target variant."""

    __tablename__ = "match_candidates"
    __table_args__ = (UniqueConstraint("offer_id", "target_variant_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    offer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("product_offers.id", ondelete="CASCADE"))
    target_variant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("product_variants.id", ondelete="CASCADE")
    )
    confidence: Mapped[float] = mapped_column(Float)
    reasons: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    status: Mapped[MatchStatus] = mapped_column(
        _enum(MatchStatus, "match_status"), default=MatchStatus.PENDING, index=True
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
