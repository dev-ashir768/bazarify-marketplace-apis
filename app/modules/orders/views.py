"""Shapes orders for customers and admins (one place, so both see consistent data)."""

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.modules.orders.fulfilment import derive_order_status
from app.modules.orders.insights import customer_history
from app.modules.orders.models import Order, OrderStatusEvent, VendorOrder
from app.modules.orders.schemas import (
    AdminOrderOut,
    AdminVendorPartOut,
    OrderItemOut,
    OrderOut,
    StatusEventOut,
    VendorPartOut,
)
from app.modules.providers.models import Provider


async def _vendor_parts(session: AsyncSession, order: Order) -> list[VendorOrder]:
    """Always load parts with their items explicitly (never via lazy loading, which async
    SQLAlchemy can't do on objects created in this same session)."""
    rows = await session.scalars(
        select(VendorOrder)
        .where(VendorOrder.order_id == order.id)
        .options(selectinload(VendorOrder.items))
        .order_by(VendorOrder.number)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def _vendor_names(session: AsyncSession, parts: list[VendorOrder]) -> dict[uuid.UUID, str]:
    ids = {vo.provider_id for vo in parts}
    return {p.id: p.name for p in await session.scalars(select(Provider).where(Provider.id.in_(ids)))}


async def _history(session: AsyncSession, order: Order) -> list[StatusEventOut]:
    rows = await session.scalars(
        select(OrderStatusEvent)
        .where(OrderStatusEvent.order_id == order.id, OrderStatusEvent.vendor_order_id.is_(None))
        .order_by(OrderStatusEvent.id)
    )
    return [StatusEventOut.model_validate(e) for e in rows]


def _part(vo: VendorOrder, vendor_name: str) -> dict[str, Any]:
    return {
        "number": vo.number,
        "vendor_name": vendor_name,
        "state": vo.state,
        "payment_status": vo.payment_status,
        "tracking_number": vo.tracking_number,
        "items_total": vo.items_total,
        "delivery_fee": vo.delivery_fee,
        "cod_amount": vo.cod_amount,
        "items": [OrderItemOut.model_validate(i) for i in vo.items],
    }


def _base(order: Order, parts: list[VendorOrder]) -> dict[str, Any]:
    return {
        "number": order.number,
        # Derived from the same snapshot of parts shown alongside it, so the two never disagree
        # even if a worker commits between our two reads (stored status is identical otherwise).
        "status": derive_order_status([p.state for p in parts]) if parts else order.status,
        "payment_method": order.payment_method,
        "currency": order.currency,
        "items_total": order.items_total,
        "delivery_total": order.delivery_total,
        "grand_total": order.grand_total,
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
        "customer_email": order.customer_email,
        "address_line": order.address_line,
        "city": order.city,
        "area": order.area,
        "created_at": order.created_at,
    }


async def order_out(session: AsyncSession, order: Order) -> OrderOut:
    vendor_parts = await _vendor_parts(session, order)
    names = await _vendor_names(session, vendor_parts)
    return OrderOut(
        **_base(order, vendor_parts),
        parts=[VendorPartOut(**_part(vo, names.get(vo.provider_id, "Vendor"))) for vo in vendor_parts],
        history=await _history(session, order),
    )


async def admin_order_out(session: AsyncSession, order: Order) -> AdminOrderOut:
    vendor_parts = await _vendor_parts(session, order)
    names = await _vendor_names(session, vendor_parts)
    history = [
        StatusEventOut.model_validate(e)
        for e in await session.scalars(
            select(OrderStatusEvent)
            .where(OrderStatusEvent.order_id == order.id)
            .order_by(OrderStatusEvent.id)
        )
    ]
    parts = [VendorPartOut(**_part(vo, names.get(vo.provider_id, "Vendor"))) for vo in vendor_parts]
    admin_parts = [
        AdminVendorPartOut(
            **_part(vo, names.get(vo.provider_id, "Vendor")),
            id=vo.id,
            provider_id=vo.provider_id,
            external_order_id=vo.external_order_id,
            submit_attempts=vo.submit_attempts,
            last_error=vo.last_error,
            submitted_at=vo.submitted_at,
            last_synced_at=vo.last_synced_at,
            vendor_status=vo.vendor_status,
            cancel_reason=vo.cancel_reason,
            cancel_note=vo.cancel_note,
            confirmed_at=vo.confirmed_at,
            shipped_at=vo.shipped_at,
            closed_at=vo.closed_at,
        )
        for vo in vendor_parts
    ]
    return AdminOrderOut(
        **_base(order, vendor_parts),
        parts=parts,
        history=history,
        id=order.id,
        user_id=order.user_id,
        ip=order.ip,
        admin_parts=admin_parts,
        customer_history=await customer_history(session, order.customer_phone),
    )
