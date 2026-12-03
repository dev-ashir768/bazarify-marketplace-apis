"""Orders (SRS 16, cash on delivery).

orders               : what the customer placed (guest or logged-in). One per checkout.
vendor_orders        : the part of an order fulfilled by one vendor (SRS "provider_orders"):
                       each vendor ships separately, charges its own delivery fee, and receives
                       its part through its own order API.
order_items          : immutable snapshot of what was bought (title/price at order time).
order_status_events  : append-only history of every status change (system, vendor, admin).
vendor_order_api_logs: every call to a vendor's order API (what we sent, what came back), with
                       customer personal data masked. Evidence for disputes and debugging.

Order totals and statuses are snapshots: later catalog/price changes never alter a placed order.
"""

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    Enum,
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
from app.modules.providers.order_contract import CancelReason, VendorOrderState


def _enum(e: type[enum.Enum], name: str) -> Enum:
    return Enum(e, name=name, values_callable=lambda x: [m.value for m in x])


class OrderStatus(enum.StrEnum):
    """Customer-facing summary of the vendor orders."""

    PLACED = "placed"  # accepted by us, being sent to vendors
    PROCESSING = "processing"  # all vendors have it
    PARTIALLY_SHIPPED = "partially_shipped"
    SHIPPED = "shipped"
    PARTIALLY_DELIVERED = "partially_delivered"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"
    ACTION_REQUIRED = "action_required"  # a vendor order failed; admin must resolve


class PaymentMethod(enum.StrEnum):
    COD = "cod"


class PaymentStatus(enum.StrEnum):
    COD_PENDING = "cod_pending"  # cash to be collected on delivery
    COD_COLLECTED = "cod_collected"  # delivered => collected by the vendor's courier
    NOT_COLLECTED = "not_collected"  # cancelled / returned


class Order(TimestampMixin, Base):
    __tablename__ = "orders"
    __table_args__ = (
        Index("ix_orders_created_at", "created_at"),
        Index("ix_orders_phone", "customer_phone"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    number: Mapped[str] = mapped_column(String(20), unique=True)  # BZ-261203-7K3QX9 (customer-facing)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    # Guests track their order with a secret link; only its hash is stored.
    guest_token_hash: Mapped[str | None] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(80), unique=True)

    customer_name: Mapped[str] = mapped_column(String(120))
    customer_phone: Mapped[str] = mapped_column(String(20))
    customer_email: Mapped[str | None] = mapped_column(String(320))
    address_line: Mapped[str] = mapped_column(String(300))
    city: Mapped[str] = mapped_column(String(80))
    area: Mapped[str | None] = mapped_column(String(120))
    postal_code: Mapped[str | None] = mapped_column(String(12))
    notes: Mapped[str | None] = mapped_column(String(500))

    status: Mapped[OrderStatus] = mapped_column(_enum(OrderStatus, "order_status"), index=True)
    payment_method: Mapped[PaymentMethod] = mapped_column(_enum(PaymentMethod, "payment_method"))
    currency: Mapped[str] = mapped_column(String(3))
    items_total: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    delivery_total: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    grand_total: Mapped[Decimal] = mapped_column(Numeric(12, 2))

    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(300))

    vendor_orders: Mapped[list["VendorOrder"]] = relationship(
        back_populates="order", lazy="selectin", order_by="VendorOrder.number"
    )


class VendorOrder(TimestampMixin, Base):
    __tablename__ = "vendor_orders"
    __table_args__ = (
        UniqueConstraint("order_id", "provider_id"),
        Index("ix_vendor_orders_state", "state"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    number: Mapped[str] = mapped_column(String(24), unique=True)  # BZ-261203-7K3QX9-1: sent to the vendor
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    provider_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("providers.id", ondelete="RESTRICT"), index=True
    )
    state: Mapped[VendorOrderState] = mapped_column(_enum(VendorOrderState, "vendor_order_state"))
    payment_status: Mapped[PaymentStatus] = mapped_column(_enum(PaymentStatus, "payment_status"))

    items_total: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    delivery_fee: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    cod_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))

    external_order_id: Mapped[str | None] = mapped_column(String(255))
    tracking_number: Mapped[str | None] = mapped_column(String(120))
    submit_attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    vendor_status: Mapped[str | None] = mapped_column(String(100))  # vendor's own wording
    cancel_reason: Mapped[CancelReason | None] = mapped_column(_enum(CancelReason, "cancel_reason"))
    cancel_note: Mapped[str | None] = mapped_column(String(500))  # vendor's/admin's words
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    shipped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # delivered/cancelled/...
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    order: Mapped[Order] = relationship(back_populates="vendor_orders")
    items: Mapped[list["OrderItem"]] = relationship(back_populates="vendor_order", lazy="selectin")


class OrderItem(Base):
    __tablename__ = "order_items"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    vendor_order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("vendor_orders.id", ondelete="CASCADE"), index=True
    )
    # References may disappear later (product merged/removed); the snapshot below never does.
    product_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("products.id", ondelete="SET NULL"), index=True
    )
    variant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("product_variants.id", ondelete="SET NULL")
    )
    offer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("product_offers.id", ondelete="SET NULL"))
    external_product_id: Mapped[str] = mapped_column(String(255))
    external_variant_id: Mapped[str] = mapped_column(String(255))
    provider_sku: Mapped[str | None] = mapped_column(String(100))
    title: Mapped[str] = mapped_column(String(300))
    options: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    image_url: Mapped[str | None] = mapped_column(String(2048))
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    quantity: Mapped[int] = mapped_column(Integer)
    line_total: Mapped[Decimal] = mapped_column(Numeric(12, 2))

    vendor_order: Mapped[VendorOrder] = relationship(back_populates="items")


class OrderStatusEvent(Base):
    __tablename__ = "order_status_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    vendor_order_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("vendor_orders.id", ondelete="CASCADE")
    )
    from_state: Mapped[str | None] = mapped_column(String(30))
    to_state: Mapped[str] = mapped_column(String(30))
    source: Mapped[str] = mapped_column(String(20))  # system | vendor | admin | customer
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    note: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class VendorOrderApiLog(Base):
    __tablename__ = "vendor_order_api_logs"
    __table_args__ = (Index("ix_vendor_api_logs_provider_time", "provider_id", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    vendor_order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("vendor_orders.id", ondelete="CASCADE"), index=True
    )
    provider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("providers.id", ondelete="CASCADE"))
    operation: Mapped[str] = mapped_column(String(20))  # place | lookup | get | cancel
    success: Mapped[bool] = mapped_column(default=True)
    duration_ms: Mapped[int] = mapped_column(Integer)
    request: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
