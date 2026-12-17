"""Seasonal promotions: an admin lifts chosen stores / categories / keywords up the rankings."""

import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin


class PromotionStrength(enum.StrEnum):
    LIGHT = "light"
    MEDIUM = "medium"
    STRONG = "strong"


# Added to the search score multiplier (normally ~1..4.5). Relevance still decides *which*
# products match; this only decides who comes first among them.
STRENGTH_WEIGHT: dict[PromotionStrength, float] = {
    PromotionStrength.LIGHT: 2.0,
    PromotionStrength.MEDIUM: 5.0,
    PromotionStrength.STRONG: 12.0,
}


class Promotion(TimestampMixin, Base):
    __tablename__ = "promotions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100))  # "Ramadan 2027"
    strength: Mapped[PromotionStrength] = mapped_column(
        Enum(PromotionStrength, name="promotion_strength", values_callable=lambda x: [m.value for m in x]),
        default=PromotionStrength.MEDIUM,
    )
    # A product is boosted if it is sold by one of `stores` or sits in one of `categories`
    # (paths, subcategories included). `keywords` narrows that to titles containing any of
    # them ("noor-e-ilaham" + "cap", "prayer mat"); with no stores/categories, keywords alone match.
    # `products` are boosted regardless of the other targets.
    stores: Mapped[list[str]] = mapped_column(JSONB, default=list)
    categories: Mapped[list[str]] = mapped_column(JSONB, default=list)
    keywords: Mapped[list[str]] = mapped_column(JSONB, default=list)
    products: Mapped[list[str]] = mapped_column(JSONB, default=list)  # hand-picked product ids
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    show_on_home: Mapped[bool] = mapped_column(Boolean, default=False)
    home_title: Mapped[str | None] = mapped_column(String(80))
    home_limit: Mapped[int] = mapped_column(Integer, default=10)
