"""Provider-neutral order contract (SRS 16): what we send to a vendor's order API and what we
expect back. Each vendor adapter maps these to its real API once the vendor's docs are in.

Vendor statuses are normalized to VendorOrderState so the rest of the platform never deals
with vendor-specific wording.
"""

import enum
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


class VendorOrderState(enum.StrEnum):
    PENDING_SUBMISSION = "pending_submission"  # created by us, not yet accepted by the vendor API
    SUBMITTED = "submitted"  # vendor API accepted the order
    CONFIRMED = "confirmed"  # vendor confirmed it will fulfil
    SHIPPED = "shipped"
    DELIVERED = "delivered"  # COD collected on delivery
    CANCELLED = "cancelled"
    RETURNED = "returned"
    FAILED = "failed"  # we could not submit it (after retries); needs admin action


class CancelReason(enum.StrEnum):
    """Why a vendor order was cancelled or returned (vendor wording is mapped to one of these)."""

    FAKE_ORDER = "fake_order"  # vendor's verification flagged it
    CUSTOMER_UNREACHABLE = "customer_unreachable"  # confirmation call not answered
    CUSTOMER_REFUSED = "customer_refused"  # refused at the door / on the call
    CUSTOMER_REQUEST = "customer_request"  # customer asked to cancel
    OUT_OF_STOCK = "out_of_stock"
    ADDRESS_ISSUE = "address_issue"  # wrong/incomplete address, area not served
    VENDOR_ISSUE = "vendor_issue"  # vendor couldn't fulfil for its own reasons
    OTHER = "other"


TERMINAL_STATES = {VendorOrderState.DELIVERED, VendorOrderState.CANCELLED, VendorOrderState.RETURNED}


@dataclass(frozen=True, slots=True)
class OrderCustomer:
    name: str
    phone: str
    email: str | None
    address_line: str
    city: str
    area: str | None
    postal_code: str | None
    notes: str | None


@dataclass(frozen=True, slots=True)
class OrderLine:
    external_product_id: str
    external_variant_id: str
    provider_sku: str | None
    title: str
    quantity: int
    unit_price: Decimal
    # Vendor warehouses from the last sync: [{location_id, name, quantity, is_default}]
    locations: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class VendorOrderRequest:
    reference: str  # our vendor-order number; send it to the vendor so it can dedupe retries
    customer: OrderCustomer
    lines: list[OrderLine]
    currency: str
    items_total: Decimal
    delivery_fee: Decimal
    cod_amount: Decimal  # cash the courier collects from the customer for this vendor's part


@dataclass(frozen=True, slots=True)
class VendorOrderResult:
    external_order_id: str
    state: VendorOrderState = VendorOrderState.SUBMITTED
    tracking_number: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)  # vendor's response (kept in the API log)
    vendor_status: str | None = None  # the vendor's own status text, e.g. "Call Not Answered"
    cancel_reason: CancelReason | None = None  # for CANCELLED / RETURNED
    reason_text: str | None = None  # vendor's own words for the reason


class VendorOrderError(Exception):
    """The vendor rejected or failed the request.

    retryable=True  -> transient (timeout, 5xx, rate limit): retry later.
    retryable=False -> permanent (invalid item, out of stock at vendor): stop, needs admin.
    """

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable
