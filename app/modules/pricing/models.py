"""Price and inventory history per offer (SRS 7). Rows are append-only; written only on change."""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, DateTime, Enum, ForeignKey, Index, Integer, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.modules.providers.normalized import StockStatus


class PriceHistory(Base):
    __tablename__ = "price_history"
    __table_args__ = (Index("ix_price_history_offer_time", "offer_id", "recorded_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    offer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("product_offers.id", ondelete="CASCADE"))
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    compare_at_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class InventoryHistory(Base):
    __tablename__ = "inventory_history"
    __table_args__ = (Index("ix_inventory_history_offer_time", "offer_id", "recorded_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    offer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("product_offers.id", ondelete="CASCADE"))
    stock_quantity: Mapped[int | None] = mapped_column(Integer)
    stock_status: Mapped[StockStatus] = mapped_column(
        Enum(
            StockStatus,
            name="stock_status",
            values_callable=lambda x: [m.value for m in x],
            create_type=False,
        )
    )
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
