"""Customer behavior tracking (SRS 13).

product_events   : append-only interaction log (views, clicks, cart, wishlist, purchases, reviews)
search_events    : one row per executed search (query, filters, result count) -> search analytics
wishlists        : a customer's saved products
recently_viewed  : last N products per user or anonymous session (fast lookups)
product_stats    : rolling engagement aggregates per product, recomputed periodically; feeds
                   popularity/trending, ranking and recommendations

Anonymous visitors are tracked by a client-generated session id (no personal data).
"""

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Enum, Float, ForeignKey, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class EventType(enum.StrEnum):
    VIEW = "view"  # product page viewed
    CLICK = "click"  # product clicked in a list (search, category, recommendation)
    ADD_TO_CART = "add_to_cart"
    REMOVE_FROM_CART = "remove_from_cart"
    WISHLIST_ADD = "wishlist_add"
    WISHLIST_REMOVE = "wishlist_remove"
    PURCHASE = "purchase"
    REVIEW_SUBMIT = "review_submit"


class EventSource(enum.StrEnum):
    SEARCH = "search"
    CATEGORY = "category"
    RECOMMENDATION = "recommendation"
    HOME = "home"
    DIRECT = "direct"
    OTHER = "other"


class ProductEvent(Base):
    __tablename__ = "product_events"
    __table_args__ = (
        Index("ix_product_events_product_time", "product_id", "created_at"),
        Index("ix_product_events_type_time", "event_type", "created_at"),
        Index("ix_product_events_session_time", "session_id", "created_at"),
        Index("ix_product_events_user_time", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_type: Mapped[EventType] = mapped_column(
        Enum(EventType, name="product_event_type", values_callable=lambda x: [m.value for m in x])
    )
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    session_id: Mapped[str | None] = mapped_column(String(64))
    source: Mapped[EventSource | None] = mapped_column(
        Enum(EventSource, name="product_event_source", values_callable=lambda x: [m.value for m in x])
    )
    # e.g. {"search_id": "...", "position": 3, "rec_kind": "similar"}
    context: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SearchEvent(Base):
    __tablename__ = "search_events"
    __table_args__ = (Index("ix_search_events_query_time", "normalized_query", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    query: Mapped[str | None] = mapped_column(String(200))
    normalized_query: Mapped[str | None] = mapped_column(String(200))
    filters: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    results_count: Mapped[int] = mapped_column(Integer)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    session_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class Wishlist(Base):
    __tablename__ = "wishlists"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RecentlyViewed(Base):
    __tablename__ = "recently_viewed"
    __table_args__ = (Index("ix_recently_viewed_owner_time", "owner", "viewed_at"),)

    # "u:<user_id>" or "s:<session_id>"
    owner: Mapped[str] = mapped_column(String(80), primary_key=True)
    product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), primary_key=True
    )
    viewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProductStats(Base):
    __tablename__ = "product_stats"

    product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), primary_key=True
    )
    views_24h: Mapped[int] = mapped_column(Integer, default=0)
    views_7d: Mapped[int] = mapped_column(Integer, default=0)
    views_30d: Mapped[int] = mapped_column(Integer, default=0)
    clicks_30d: Mapped[int] = mapped_column(Integer, default=0)
    carts_30d: Mapped[int] = mapped_column(Integer, default=0)
    wishlist_adds_30d: Mapped[int] = mapped_column(Integer, default=0)
    purchases_30d: Mapped[int] = mapped_column(Integer, default=0)
    popularity_score: Mapped[float] = mapped_column(Float, default=0, index=True)
    trending_score: Mapped[float] = mapped_column(Float, default=0, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
