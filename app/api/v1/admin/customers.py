"""Customers (shopper accounts) for the portal: who they are, how they sign in, what they ordered,
where they're signed in, and what staff did to the account. Staff accounts live under /admin/users."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel
from sqlalchemy import func, or_, select

from app.api.v1.admin.access import AuditLogOut
from app.core.deps import SessionDep, require_permission
from app.core.exceptions import NotFoundError
from app.modules.audit.models import AuditLog
from app.modules.orders.models import Order, OrderStatus
from app.modules.orders.schemas import Page
from app.modules.users.models import CUSTOMER, AuthIdentity, RefreshToken, Role, User, UserAddress
from app.modules.users.repository import UserRepository
from app.modules.users.schemas import AddressOut
from app.modules.users.service import AuthService

router = APIRouter(prefix="/admin/customers", tags=["admin: customers"])

CanRead = Annotated[User, Depends(require_permission("customers:read"))]
CanManage = Annotated[User, Depends(require_permission("customers:manage"))]

# Orders that count towards "spent": everything that wasn't cancelled.
_COUNTED = Order.status != OrderStatus.CANCELLED


class CustomerListItem(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str | None
    phone: str | None
    avatar_url: str | None
    is_active: bool
    email_verified: bool
    has_password: bool
    providers: list[str]
    created_at: datetime
    last_login_at: datetime | None
    orders_count: int
    total_spent: Decimal


class IdentityOut(BaseModel):
    provider: str
    email: str | None
    linked_at: datetime
    last_login_at: datetime | None


class SessionOut(BaseModel):
    signed_in_at: datetime
    expires_at: datetime
    user_agent: str | None
    ip: str | None


class CustomerOrder(BaseModel):
    id: uuid.UUID
    number: str
    status: OrderStatus
    grand_total: Decimal
    city: str
    created_at: datetime


class CustomerDetail(CustomerListItem):
    identities: list[IdentityOut]
    addresses: list[AddressOut]
    recent_orders: list[CustomerOrder]
    delivered_count: int
    cancelled_count: int
    guest_orders_with_same_phone: int  # placed without signing in; not linked to this account
    sessions: list[SessionOut]  # devices currently signed in
    history: list[AuditLogOut]  # what staff did to this account


class CustomerUpdateIn(BaseModel):
    is_active: bool


def _customers() -> Any:
    """Shopper accounts: anyone without a role beyond `customer`."""
    return select(User).where(~User.roles.any(Role.name != CUSTOMER))


def _stats() -> tuple[Any, Any]:
    orders = (
        select(
            Order.user_id.label("uid"),
            func.count().label("n"),
            func.coalesce(func.sum(Order.grand_total), 0).label("spent"),
        )
        .where(Order.user_id.is_not(None), _COUNTED)
        .group_by(Order.user_id)
        .subquery()
    )
    login = (
        select(RefreshToken.user_id.label("uid"), func.max(RefreshToken.created_at).label("last"))
        .group_by(RefreshToken.user_id)
        .subquery()
    )
    return orders, login


async def _providers(session: SessionDep, ids: list[uuid.UUID]) -> dict[uuid.UUID, list[str]]:
    out: dict[uuid.UUID, list[str]] = {}
    if ids:
        rows = await session.execute(
            select(AuthIdentity.user_id, AuthIdentity.provider).where(AuthIdentity.user_id.in_(ids))
        )
        for uid, provider in rows:
            out.setdefault(uid, []).append(provider)
    return out


def _item(u: User, providers: list[str], n: int, spent: Decimal, last: datetime | None) -> dict[str, object]:
    return {
        "id": u.id,
        "email": u.email,
        "full_name": u.full_name,
        "phone": u.phone,
        "avatar_url": u.avatar_url,
        "is_active": u.is_active,
        "email_verified": u.email_verified_at is not None,
        "has_password": u.has_password,
        "providers": sorted(providers),
        "created_at": u.created_at,
        "last_login_at": last,
        "orders_count": n,
        "total_spent": spent,
    }


@router.get("", response_model=Page[CustomerListItem])
async def list_customers(
    _: CanRead,
    session: SessionDep,
    q: str | None = None,
    state: Literal["active", "disabled"] | None = None,
    signup: Literal["google", "password"] | None = None,
    sort: Literal["newest", "spent", "orders"] = "newest",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[CustomerListItem]:
    orders, login = _stats()
    base = _customers()
    if q and q.strip():
        like = f"%{q.strip()}%"
        base = base.where(or_(User.email.ilike(like), User.full_name.ilike(like), User.phone.ilike(like)))
    if state:
        base = base.where(User.is_active.is_(state == "active"))
    if signup == "google":
        base = base.where(User.id.in_(select(AuthIdentity.user_id).where(AuthIdentity.provider == "google")))
    elif signup == "password":
        base = base.where(User.password_hash.is_not(None))
    total = await session.scalar(select(func.count()).select_from(base.subquery())) or 0

    n, spent = func.coalesce(orders.c.n, 0), func.coalesce(orders.c.spent, 0)
    query = (
        base.add_columns(n, spent, login.c.last)
        .outerjoin(orders, orders.c.uid == User.id)
        .outerjoin(login, login.c.uid == User.id)
    )
    order = {"newest": User.created_at.desc(), "spent": spent.desc(), "orders": n.desc()}[sort]
    rows = (await session.execute(query.order_by(order, User.id).limit(limit).offset(offset))).all()
    providers = await _providers(session, [r[0].id for r in rows])
    items = [
        CustomerListItem(**_item(u, providers.get(u.id, []), int(cnt), Decimal(sp), last))
        for u, cnt, sp, last in rows
    ]
    return Page(items=items, total=total, limit=limit, offset=offset)


async def _customer(session: SessionDep, customer_id: uuid.UUID) -> User:
    user: User | None = await session.scalar(_customers().where(User.id == customer_id))
    if user is None:
        raise NotFoundError("Customer not found")
    return user


@router.get("/{customer_id}", response_model=CustomerDetail)
async def get_customer(customer_id: uuid.UUID, _: CanRead, session: SessionDep) -> CustomerDetail:
    u = await _customer(session, customer_id)
    now = func.now()

    identities = list(await session.scalars(select(AuthIdentity).where(AuthIdentity.user_id == u.id)))
    addresses = list(
        await session.scalars(
            select(UserAddress)
            .where(UserAddress.user_id == u.id)
            .order_by(UserAddress.is_default.desc(), UserAddress.created_at)
        )
    )
    recent = list(
        await session.scalars(
            select(Order).where(Order.user_id == u.id).order_by(Order.created_at.desc()).limit(20)
        )
    )
    counts = {
        st: int(c)
        for st, c in await session.execute(
            select(Order.status, func.count()).where(Order.user_id == u.id).group_by(Order.status)
        )
    }
    n = sum(c for st, c in counts.items() if st != OrderStatus.CANCELLED)
    spent = await session.scalar(
        select(func.coalesce(func.sum(Order.grand_total), 0)).where(Order.user_id == u.id, _COUNTED)
    )
    guest = 0
    if u.phone:
        guest = int(
            await session.scalar(
                select(func.count()).where(Order.user_id.is_(None), Order.customer_phone == u.phone)
            )
            or 0
        )
    tokens = list(
        await session.scalars(
            select(RefreshToken)
            .where(
                RefreshToken.user_id == u.id,
                RefreshToken.revoked_at.is_(None),
                RefreshToken.expires_at > now,
            )
            .order_by(RefreshToken.created_at.desc())
            .limit(20)
        )
    )
    last = await session.scalar(select(func.max(RefreshToken.created_at)).where(RefreshToken.user_id == u.id))
    history = list(
        await session.scalars(
            select(AuditLog)
            .where(AuditLog.resource_type == "customers", AuditLog.resource_id == str(u.id))
            .order_by(AuditLog.id.desc())
            .limit(50)
        )
    )
    base = _item(u, [i.provider for i in identities], n, Decimal(spent or 0), last)
    return CustomerDetail(
        **base,
        identities=[
            IdentityOut(
                provider=i.provider, email=i.email, linked_at=i.created_at, last_login_at=i.last_login_at
            )
            for i in identities
        ],
        addresses=[AddressOut.model_validate(a, from_attributes=True) for a in addresses],
        recent_orders=[
            CustomerOrder(
                id=o.id,
                number=o.number,
                status=o.status,
                grand_total=o.grand_total,
                city=o.city,
                created_at=o.created_at,
            )
            for o in recent
        ],
        delivered_count=counts.get(OrderStatus.DELIVERED, 0),
        cancelled_count=counts.get(OrderStatus.CANCELLED, 0),
        guest_orders_with_same_phone=guest,
        sessions=[
            SessionOut(signed_in_at=t.created_at, expires_at=t.expires_at, user_agent=t.user_agent, ip=t.ip)
            for t in tokens
        ],
        history=[AuditLogOut.model_validate(h) for h in history],
    )


@router.patch("/{customer_id}", response_model=CustomerListItem)
async def update_customer(
    customer_id: uuid.UUID, data: CustomerUpdateIn, _: CanManage, session: SessionDep
) -> CustomerListItem:
    """Disable or re-enable an account. Disabling signs the customer out everywhere at once."""
    u = await _customer(session, customer_id)
    if u.is_active != data.is_active:
        u.is_active = data.is_active
        if not data.is_active:
            await AuthService(UserRepository(session)).logout_all(u.id)
    await session.flush()
    out = await list_customers(_, session, q=u.email, limit=1)
    return next(i for i in out.items if i.id == u.id)


@router.post("/{customer_id}/sign-out", status_code=status.HTTP_204_NO_CONTENT)
async def sign_out_everywhere(customer_id: uuid.UUID, _: CanManage, session: SessionDep) -> None:
    u = await _customer(session, customer_id)
    await AuthService(UserRepository(session)).logout_all(u.id)
