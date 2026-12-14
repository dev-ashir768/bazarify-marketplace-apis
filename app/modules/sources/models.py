"""Vendor sources: platforms that host many vendors behind one API (Orio OMS).

vendor_sources : one row per platform account (encrypted token).
source_vendors : the platform's vendor directory, refreshed on demand. Admins browse it, look at
                 a vendor's stores, and import the vendor: that creates a normal provider
                 with a Bazarify code (BZ-V-0001…, adapter "orio") syncing only the stores they
                 enabled. `provider_id` links the directory entry to that provider.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin


class VendorSource(TimestampMixin, Base):
    __tablename__ = "vendor_sources"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    code: Mapped[str] = mapped_column(String(50), unique=True)  # e.g. "orio"
    name: Mapped[str] = mapped_column(String(200))
    adapter_key: Mapped[str] = mapped_column(String(50))  # adapter used for imported vendors
    api_base_url: Mapped[str] = mapped_column(String(500))
    encrypted_token: Mapped[bytes] = mapped_column(LargeBinary)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    vendor_count: Mapped[int] = mapped_column(Integer, default=0)
    last_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_refresh_error: Mapped[str | None] = mapped_column(String(1000))


class SourceVendor(Base):
    __tablename__ = "source_vendors"
    __table_args__ = (
        UniqueConstraint("source_id", "external_id"),
        Index("ix_source_vendors_products", "source_id", "product_count"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vendor_sources.id", ondelete="CASCADE"))
    external_id: Mapped[str] = mapped_column(String(50))  # Orio acno
    business_name: Mapped[str | None] = mapped_column(String(200))  # as the platform sends it
    name: Mapped[str] = mapped_column(String(200))  # display: business name, else first store name, else id
    stores: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    store_count: Mapped[int] = mapped_column(Integer, default=0)
    product_count: Mapped[int] = mapped_column(Integer, default=0)
    shipment_count: Mapped[int] = mapped_column(Integer, default=0)
    provider_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("providers.id", ondelete="SET NULL"), unique=True
    )
    is_listed: Mapped[bool] = mapped_column(Boolean, default=True)  # False = gone from the platform
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
