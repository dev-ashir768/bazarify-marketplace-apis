import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from app.core.deps import SessionDep, require_permission
from app.core.exceptions import NotFoundError
from app.modules.orders.fulfilment import FulfilmentService
from app.modules.orders.models import Order, OrderStatus, VendorOrder
from app.modules.orders.schemas import AdminOrderListItem, AdminOrderOut, Page, VendorStateIn
from app.modules.orders.tasks import dispatch_submit
from app.modules.orders.views import admin_order_out
from app.modules.users.models import User

router = APIRouter(prefix="/admin", tags=["admin: orders"])

CanRead = Annotated[User, Depends(require_permission("orders:read"))]
CanManage = Annotated[User, Depends(require_permission("orders:manage"))]


class NoteIn(BaseModel):
    note: str | None = Field(default=None, max_length=500)


@router.get("/orders", response_model=Page[AdminOrderListItem])
async def list_orders(
    _: CanRead,
    session: SessionDep,
    status: OrderStatus | None = None,
    provider_id: uuid.UUID | None = None,
    q: Annotated[str | None, Query(description="order number, phone or name")] = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[AdminOrderListItem]:
    query = select(Order)
    if status:
        query = query.where(Order.status == status)
    if provider_id:
        query = query.where(Order.vendor_orders.any(VendorOrder.provider_id == provider_id))
    if q:
        like = f"%{q.strip()}%"
        query = query.where(
            or_(Order.number.ilike(like), Order.customer_phone.ilike(like), Order.customer_name.ilike(like))
        )
    if since:
        query = query.where(Order.created_at >= since)
    if until:
        query = query.where(Order.created_at < until)
    total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = await session.scalars(query.order_by(Order.created_at.desc()).limit(limit).offset(offset))
    return Page(
        items=[AdminOrderListItem.model_validate(o) for o in rows], total=total, limit=limit, offset=offset
    )


@router.get("/orders/{order_id}", response_model=AdminOrderOut)
async def get_order(order_id: uuid.UUID, _: CanRead, session: SessionDep) -> AdminOrderOut:
    order = await session.get(Order, order_id)
    if not order:
        raise NotFoundError("Order not found")
    return await admin_order_out(session, order)


async def _order_for(session: SessionDep, vo: VendorOrder) -> AdminOrderOut:
    order = await session.get(Order, vo.order_id, populate_existing=True)
    assert order is not None
    return await admin_order_out(session, order)


@router.post("/vendor-orders/{vendor_order_id}/retry", response_model=AdminOrderOut)
async def retry_vendor_order(
    vendor_order_id: uuid.UUID, admin: CanManage, session: SessionDep
) -> AdminOrderOut:
    """Resubmit a failed vendor order (after fixing the cause, e.g. vendor credentials)."""
    vo = await FulfilmentService(session).admin_retry(vendor_order_id, admin.id)
    out = await _order_for(session, vo)
    await session.commit()
    dispatch_submit(vo.id)
    return out


@router.post("/vendor-orders/{vendor_order_id}/state", response_model=AdminOrderOut)
async def set_vendor_order_state(
    vendor_order_id: uuid.UUID, data: VendorStateIn, admin: CanManage, session: SessionDep
) -> AdminOrderOut:
    """Manual status update (vendors without a status API, phone confirmations, returns)."""
    vo = await FulfilmentService(session).admin_set_state(
        vendor_order_id, data.state, admin.id, data.note, data.tracking_number
    )
    return await _order_for(session, vo)


@router.post("/vendor-orders/{vendor_order_id}/cancel", response_model=AdminOrderOut)
async def cancel_vendor_order(
    vendor_order_id: uuid.UUID, data: NoteIn, admin: CanManage, session: SessionDep
) -> AdminOrderOut:
    vo = await FulfilmentService(session).admin_cancel(vendor_order_id, admin.id, data.note)
    return await _order_for(session, vo)
