import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.core.deps import SessionDep, require_permission
from app.modules.analytics.executive import ExecutiveDashboard
from app.modules.analytics.service import AnalyticsService
from app.modules.users.models import User

router = APIRouter(prefix="/admin/analytics", tags=["admin: analytics"])

CanRead = Annotated[User, Depends(require_permission("analytics:read"))]
Days = Annotated[int, Query(ge=1, le=90)]
Limit = Annotated[int, Query(ge=1, le=100)]


@router.get("")
async def overview(_: CanRead, session: SessionDep) -> dict[str, Any]:
    """Operational health at a glance: catalog, queues needing attention, last-24h traffic."""
    return await AnalyticsService(session).overview()


@router.get("/orders")
async def orders(_: CanRead, session: SessionDep, days: Days = 30) -> dict[str, Any]:
    """Orders per day (Pakistan time), order value and status mix for the last `days` days."""
    return await AnalyticsService(session).orders(days)


@router.get("/sync")
async def sync(_: CanRead, session: SessionDep, days: Days = 7) -> list[dict[str, Any]]:
    return await AnalyticsService(session).sync(days)


@router.get("/products")
async def products(_: CanRead, session: SessionDep, days: Days = 7, limit: Limit = 10) -> dict[str, Any]:
    return await AnalyticsService(session).products(days, limit)


@router.get("/products/{product_id}")
async def product(product_id: uuid.UUID, _: CanRead, session: SessionDep, days: Days = 30) -> dict[str, Any]:
    return await AnalyticsService(session).product(product_id, days)


@router.get("/search")
async def search(_: CanRead, session: SessionDep, days: Days = 7, limit: Limit = 20) -> dict[str, Any]:
    return await AnalyticsService(session).search(days, limit)


@router.get("/recommendations")
async def recommendations(_: CanRead, session: SessionDep, days: Days = 7) -> list[dict[str, Any]]:
    return await AnalyticsService(session).recommendations(days)


@router.get("/ranking")
async def ranking(_: CanRead, session: SessionDep, limit: Limit = 10) -> dict[str, Any]:
    return await AnalyticsService(session).ranking(limit)


@router.get("/images")
async def images(_: CanRead, session: SessionDep) -> dict[str, Any]:
    return await AnalyticsService(session).images()


@router.get("/engagement")
async def engagement(_: CanRead, session: SessionDep, days: Days = 14) -> list[dict[str, Any]]:
    return await AnalyticsService(session).engagement(days)


@router.get("/executive")
async def executive(
    _: CanRead, session: SessionDep, days: Annotated[int, Query(ge=1, le=365)] = 30
) -> dict[str, Any]:
    """CEO dashboard in one call: KPIs vs the previous period, daily trend, funnel, categories,
    top products, vendors, cities, shopper activity by hour, searches and catalog health."""
    return await ExecutiveDashboard(session).build(days)
