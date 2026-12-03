"""Customer emails for orders (only when the customer gave an email address)."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.notifications.service import queue_email
from app.modules.orders.models import Order, OrderStatus

STATUS_EMAILS: dict[OrderStatus, tuple[str, str]] = {
    OrderStatus.PARTIALLY_SHIPPED: ("part of your order has shipped", "Part of your order is on its way."),
    OrderStatus.SHIPPED: ("your order has shipped", "Your order is on its way. Keep the cash ready."),
    OrderStatus.DELIVERED: ("delivered", "Your order has been delivered. Thank you for shopping with us!"),
    OrderStatus.CANCELLED: (
        "cancelled",
        "Your order has been cancelled. Nothing will be delivered or charged.",
    ),
}


def _track_url(order: Order, guest_token: str | None) -> str:
    base = get_settings().frontend_url.rstrip("/")
    if order.user_id:
        return f"{base}/account/orders/{order.number}"
    if guest_token:
        return f"{base}/orders/track?number={order.number}&token={guest_token}"
    return f"{base}/orders/track?number={order.number}"  # the page asks for the phone number


async def _context(session: AsyncSession, order: Order, guest_token: str | None) -> dict[str, Any]:
    from app.modules.orders.views import order_out  # local import: views <-> fulfilment

    view = (await order_out(session, order)).model_dump(mode="json")
    return {
        "name": order.customer_name.split(" ")[0],
        "number": order.number,
        "parts": view["parts"],
        "grand_total": view["grand_total"],
        "address": ", ".join(x for x in (order.address_line, order.area, order.city) if x),
        "track_url": _track_url(order, guest_token),
    }


async def queue_order_placed(session: AsyncSession, order: Order, guest_token: str | None) -> bool:
    if not order.customer_email:
        return False
    queue_email(
        session,
        order.customer_email,
        "order_placed",
        await _context(session, order, guest_token),
        user_id=order.user_id,
        order_id=order.id,
    )
    return True


async def queue_status_change(session: AsyncSession, order: Order, status: OrderStatus) -> bool:
    if not order.customer_email or status not in STATUS_EMAILS:
        return False
    headline, message = STATUS_EMAILS[status]
    ctx = {**await _context(session, order, None), "headline": headline, "message": message}
    queue_email(session, order.customer_email, "order_status", ctx, user_id=order.user_id, order_id=order.id)
    return True
