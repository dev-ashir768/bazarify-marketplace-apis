"""Storefront content managed from the admin portal (home page banners)."""

import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin


class BannerPlacement(enum.StrEnum):
    HERO = "hero"  # big carousel at the top of the home page
    SIDE_TOP = "side_top"  # small carousel, right column, top
    SIDE_BOTTOM = "side_bottom"  # small carousel, right column, bottom


class Banner(TimestampMixin, Base):
    __tablename__ = "banners"
    __table_args__ = (Index("ix_banners_placement_order", "placement", "sort_order"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    placement: Mapped[BannerPlacement] = mapped_column(
        Enum(BannerPlacement, name="banner_placement", values_callable=lambda x: [m.value for m in x])
    )
    title: Mapped[str] = mapped_column(String(120))  # internal name, shown in the portal
    alt_text: Mapped[str] = mapped_column(String(200))  # what the banner says, for screen readers
    link_url: Mapped[str | None] = mapped_column(String(1000))
    storage_key: Mapped[str] = mapped_column(String(64))  # sha256 of the re-encoded WebP
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    size_bytes: Mapped[int] = mapped_column(Integer)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Optional schedule (e.g. a sale): shown only between these times.
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
