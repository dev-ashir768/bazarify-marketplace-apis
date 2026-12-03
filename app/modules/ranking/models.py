"""Ranking rules, scores and history (SRS 11), plus computation run records.

ranking_rules            : weights per scope. scope_key "default" or a category id; the most
                           specific active rule for a product's category (or its ancestors) wins.
product_rankings         : current score + factor values + contributions (explainable).
product_ranking_history  : appended when a product's score moves by >= 0.01.
model_versions           : one row per ranking / recommendation computation run.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin

DEFAULT_SCOPE = "default"


class RankingRule(TimestampMixin, Base):
    __tablename__ = "ranking_rules"
    __table_args__ = (
        Index("uq_ranking_rules_active_scope", "scope_key", unique=True, postgresql_where=text("is_active")),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(String(500))
    scope_key: Mapped[str] = mapped_column(String(64))  # "default" | str(category_id)
    category_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("categories.id", ondelete="CASCADE"))
    weights: Mapped[dict[str, float]] = mapped_column(JSONB)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class ProductRanking(Base):
    __tablename__ = "product_rankings"

    product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), primary_key=True
    )
    score: Mapped[float] = mapped_column(Float, index=True)
    factors: Mapped[dict[str, float]] = mapped_column(JSONB)
    contributions: Mapped[dict[str, float]] = mapped_column(JSONB)
    rule_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("ranking_rules.id", ondelete="SET NULL"))
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProductRankingHistory(Base):
    __tablename__ = "product_ranking_history"
    __table_args__ = (Index("ix_ranking_history_product_time", "product_id", "computed_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"))
    score: Mapped[float] = mapped_column(Float)
    rule_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("ranking_rules.id", ondelete="SET NULL"))
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ModelVersion(Base):
    __tablename__ = "model_versions"
    __table_args__ = (Index("ix_model_versions_kind_started", "kind", "started_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(50))  # "ranking" | "recommendations:related" | "product_stats"
    version: Mapped[str] = mapped_column(String(50))  # algorithm version, bump when logic changes
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    rows: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="running")
    error: Mapped[str | None] = mapped_column(String(1000))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
