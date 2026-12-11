"""Stores (SRS 5 "fetch stores, where supported", SRS 17 stores / provider_store_mappings).

stores                    : storefronts shown to customers ("sold by ...").
provider_store_mappings   : provider's store id -> our store, with the raw payload and presence.

Visibility: a store is shown only while status = active.
  hidden : an admin hid it (sync never changes this)
  closed : the provider stopped listing it (reopens automatically if it comes back)
Offers of a store that isn't active are deactivated, so its products disappear from listings,
search and checkout.
"""

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin


class StoreStatus(enum.StrEnum):
    ACTIVE = "active"
    HIDDEN = "hidden"
    CLOSED = "closed"


class Store(TimestampMixin, Base):
    __tablename__ = "stores"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(220), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    city: Mapped[str | None] = mapped_column(String(80))
    description: Mapped[str | None] = mapped_column(Text)
    logo_url: Mapped[str | None] = mapped_column(String(2048))
    status: Mapped[StoreStatus] = mapped_column(
        Enum(StoreStatus, name="store_status", values_callable=lambda x: [m.value for m in x]), index=True
    )
    # Category for this store's products while they have none of their own (Orio sends none).
    # Products whose category an admin set (locked) keep it.
    default_category_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("categories.id", ondelete="SET NULL"), index=True
    )
    # Fields an admin edited: sync no longer overwrites them (same rule as products).
    locked_fields: Mapped[list[str]] = mapped_column(JSONB, default=list)


class ProviderStoreMapping(Base):
    __tablename__ = "provider_store_mappings"
    __table_args__ = (UniqueConstraint("provider_id", "external_store_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    provider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("providers.id", ondelete="CASCADE"))
    external_store_id: Mapped[str] = mapped_column(String(255))
    store_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("stores.id", ondelete="CASCADE"), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    is_present: Mapped[bool] = mapped_column(Boolean, default=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
