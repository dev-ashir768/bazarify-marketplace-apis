"""Checkout (cash on delivery) and order tracking. Guests can order; logged-in users get history."""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import select

from app.core.deps import CurrentUser, OptionalUser, SessionDep, VisitorSession
from app.core.exceptions import AppError, NotFoundError
from app.core.rate_limit import client_ip, enforce, ip_rate_limit
from app.modules.notifications.tasks import kick as kick_email
from app.modules.orders.checkout import CheckoutService, QuoteRejectedError, hash_token
from app.modules.orders.emails import queue_order_placed
from app.modules.orders.models import Order
from app.modules.orders.schemas import (
    AdminOrderListItem,
    OrderOut,
    PlacedOrderOut,
    PlaceOrderIn,
    QuoteIn,
    QuoteOut,
    normalize_phone,
)
from app.modules.orders.tasks import dispatch_submit
from app.modules.orders.views import order_out
from app.workers.dispatch import enqueue_search_index

router = APIRouter(tags=["checkout & orders"])


@router.post(
    "/checkout/quote",
    response_model=QuoteOut,
    dependencies=[Depends(ip_rate_limit("checkout:quote", limit=120, window_s=60))],
)
async def quote(data: QuoteIn, session: SessionDep) -> QuoteOut:
    """Prices, per-vendor delivery fees and totals for a cart. Call before showing the total."""
    return await CheckoutService(session).quote(data.items)


@router.post(
    "/checkout/orders",
    response_model=PlacedOrderOut,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "Availability or prices changed; body contains a fresh quote"}},
    dependencies=[Depends(ip_rate_limit("checkout:place", limit=10, window_s=3600))],
)
async def place_order(
    data: PlaceOrderIn,
    request: Request,
    session: SessionDep,
    user: OptionalUser,
    session_id: VisitorSession,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=80)],
) -> PlacedOrderOut | JSONResponse:
    """Place a cash-on-delivery order. Send a unique `Idempotency-Key` per checkout attempt
    (e.g. a UUID generated when the checkout page opens): retries return the same order."""
    await enforce("checkout:phone", data.customer.phone, limit=5, window_s=3600)
    try:
        order, token, changed = await CheckoutService(session).place(
            data.items,
            data.customer,
            data.payment_method,
            data.expected_total,
            idempotency_key=idempotency_key,
            user_id=user.id if user else None,
            session_id=session_id,
            ip=client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except QuoteRejectedError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "error": {"code": "quote_changed", "message": exc.message},
                "quote": exc.quote.model_dump(mode="json"),
            },
        )
    out = PlacedOrderOut(**(await order_out(session, order)).model_dump(), tracking_token=token)
    emailed = token is not None or user is not None  # new order (not an idempotent replay)
    emailed = emailed and await queue_order_placed(session, order, token)
    await session.commit()
    if emailed:
        kick_email()
    for vo in order.vendor_orders:  # no confirmation step: straight to the vendors
        dispatch_submit(vo.id)
    enqueue_search_index(changed)  # stock moved
    return out


@router.get(
    "/orders/track",
    response_model=OrderOut,
    dependencies=[Depends(ip_rate_limit("orders:track", limit=30, window_s=900))],
)
async def track_order(
    session: SessionDep,
    number: Annotated[str, Query(min_length=6, max_length=24)],
    token: str | None = None,
    phone: str | None = None,
) -> OrderOut:
    """Guest tracking: the secret link from checkout (`token`), or order number + phone."""
    order = await session.scalar(select(Order).where(Order.number == number.strip().upper()))
    allowed = False
    if order is not None and token and order.guest_token_hash:
        allowed = hmac.compare_digest(order.guest_token_hash, hash_token(token))
    elif order is not None and phone:
        try:
            allowed = hmac.compare_digest(order.customer_phone, normalize_phone(phone))
        except ValueError:
            allowed = False
    elif not token and not phone:
        raise AppError("Provide the tracking token or the phone number used for the order")
    if not order or not allowed:
        raise NotFoundError("Order not found")  # same answer either way: no order-number probing
    return await order_out(session, order)


@router.get("/users/orders", response_model=list[AdminOrderListItem])
async def my_orders(user: CurrentUser, session: SessionDep) -> list[AdminOrderListItem]:
    rows = await session.scalars(
        select(Order).where(Order.user_id == user.id).order_by(Order.created_at.desc()).limit(100)
    )
    return [AdminOrderListItem.model_validate(o) for o in rows]


@router.get("/users/orders/{number}", response_model=OrderOut)
async def my_order(number: str, user: CurrentUser, session: SessionDep) -> OrderOut:
    order = await session.scalar(
        select(Order).where(Order.number == number.upper(), Order.user_id == user.id)
    )
    if not order:
        raise NotFoundError("Order not found")
    return await order_out(session, order)
