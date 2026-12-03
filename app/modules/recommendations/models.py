"""Precomputed recommendation results (SRS 12).

kind "related": "customers who viewed this also viewed" from co-occurrence of interactions by the
same user/session on the same day, scored by cosine similarity. Computed by a periodic job.
Similar / trending / popular / personalized are computed on request from the index and stats.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class RecommendationResult(Base):
    __tablename__ = "recommendation_results"
    __table_args__ = (Index("ix_recommendation_results_lookup", "product_id", "kind", "score"),)

    product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(30), primary_key=True)
    related_product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), primary_key=True
    )
    score: Mapped[float] = mapped_column(Float)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
