import re
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.modules.orders.models import OrderStatus, PaymentMethod, PaymentStatus
from app.modules.providers.order_contract import CancelReason, VendorOrderState


def normalize_phone(value: str) -> str:
    """Pakistani mobile numbers to +92XXXXXXXXXX; other international numbers kept as +<digits>."""
    digits = re.sub(r"\D", "", value)
    if digits.startswith("0092"):
        digits = digits[2:]
    if digits.startswith("03") and len(digits) == 11:
        digits = "92" + digits[1:]
    if not 10 <= len(digits) <= 15:
        raise ValueError("enter a valid phone number, e.g. 03001234567")
    return "+" + digits


class CartItemIn(BaseModel):
    variant_id: uuid.UUID
    quantity: int = Field(ge=1, le=20)
    offer_id: uuid.UUID | None = None  # pin a specific vendor; default = best available offer


class QuoteIn(BaseModel):
    items: list[CartItemIn] = Field(min_length=1, max_length=50)


class CustomerIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=7, max_length=20)
    email: EmailStr | None = None
    address_line: str = Field(min_length=5, max_length=300)
    city: str = Field(min_length=2, max_length=80)
    area: str | None = Field(default=None, max_length=120)
    postal_code: str | None = Field(default=None, max_length=12)
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        return normalize_phone(v)

    @field_validator("name", "address_line", "city", "area", "notes")
    @classmethod
    def _squash(cls, v: str | None) -> str | None:
        return " ".join(v.split()) if v else v


class PlaceOrderIn(BaseModel):
    items: list[CartItemIn] = Field(min_length=1, max_length=50)
    customer: CustomerIn
    payment_method: PaymentMethod = PaymentMethod.COD
    # The total the customer saw. If prices moved since, the order is refused with a fresh quote.
    expected_total: Decimal | None = Field(default=None, ge=0)


class QuoteLine(BaseModel):
    variant_id: uuid.UUID
    offer_id: uuid.UUID
    product_id: uuid.UUID
    title: str
    options: dict[str, Any]
    image_url: str | None
    unit_price: Decimal
    quantity: int
    line_total: Decimal


class QuoteGroup(BaseModel):
    provider_id: uuid.UUID
    vendor_name: str
    items: list[QuoteLine]
    items_total: Decimal
    delivery_fee: Decimal
    total: Decimal


class QuoteProblem(BaseModel):
    variant_id: uuid.UUID
    reason: str  # unavailable | insufficient_stock | not_orderable


class QuoteOut(BaseModel):
    groups: list[QuoteGroup]
    items_total: Decimal
    delivery_total: Decimal
    grand_total: Decimal
    currency: str | None
    problems: list[QuoteProblem]

    @property
    def ok(self) -> bool:
        return not self.problems and bool(self.groups)


class OrderItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    product_id: uuid.UUID | None
    title: str
    options: dict[str, Any]
    image_url: str | None
    unit_price: Decimal
    quantity: int
    line_total: Decimal


class VendorPartOut(BaseModel):
    number: str
    vendor_name: str
    state: VendorOrderState
    payment_status: PaymentStatus
    tracking_number: str | None
    items_total: Decimal
    delivery_fee: Decimal
    cod_amount: Decimal
    items: list[OrderItemOut]


class StatusEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    to_state: str
    source: str
    note: str | None
    created_at: datetime


class OrderOut(BaseModel):
    number: str
    status: OrderStatus
    payment_method: PaymentMethod
    currency: str
    items_total: Decimal
    delivery_total: Decimal
    grand_total: Decimal
    customer_name: str
    customer_phone: str
    customer_email: str | None
    address_line: str
    city: str
    area: str | None
    created_at: datetime
    parts: list[VendorPartOut]
    history: list[StatusEventOut]


class PlacedOrderOut(OrderOut):
    # Guests only, returned once: keep it to track the order (it is never shown again).
    tracking_token: str | None = None


class AdminVendorPartOut(VendorPartOut):
    id: uuid.UUID
    provider_id: uuid.UUID
    external_order_id: str | None
    submit_attempts: int
    last_error: str | None
    submitted_at: datetime | None
    last_synced_at: datetime | None
    vendor_status: str | None  # vendor's own wording, e.g. "Call not answered"
    cancel_reason: CancelReason | None
    cancel_note: str | None
    confirmed_at: datetime | None
    shipped_at: datetime | None
    closed_at: datetime | None


class AdminOrderOut(OrderOut):
    id: uuid.UUID
    user_id: uuid.UUID | None
    ip: str | None
    admin_parts: list[AdminVendorPartOut]
    customer_history: dict[str, Any]  # all orders with this phone (see GET /admin/customers/history)


class AdminOrderListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    number: str
    status: OrderStatus
    customer_name: str
    customer_phone: str
    city: str
    grand_total: Decimal
    currency: str
    created_at: datetime


class VendorStateIn(BaseModel):
    state: VendorOrderState
    tracking_number: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=500)
    cancel_reason: CancelReason | None = None  # for cancelled / returned


class VendorCancelIn(BaseModel):
    reason: CancelReason = CancelReason.CUSTOMER_REQUEST
    note: str | None = Field(default=None, max_length=500)


class VendorApiLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    operation: str
    success: bool
    duration_ms: int
    request: dict[str, Any] | None
    response: dict[str, Any] | None
    error: str | None
    created_at: datetime


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int
