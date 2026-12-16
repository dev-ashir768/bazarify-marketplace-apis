"""Recommendation APIs (SRS 12, 18).

Responses carry `kind`; clients should send it back with click events as
`{"source": "recommendation", "context": {"rec_kind": kind}}` so recommendation performance
can be measured.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel

from app.core.deps import OptionalUser, SessionDep, VisitorSession
from app.core.exceptions import NotFoundError
from app.modules.catalog.models import Product, ProductStatus
from app.modules.catalog.schemas import ProductListItem
from app.modules.recommendations.service import RecommendationService
from app.modules.recommendations.settings import get_for_you_settings
from app.modules.search.client import get_client
from app.modules.tracking.service import owner_key

router = APIRouter(tags=["recommendations"])
Limit = Annotated[int, Query(ge=1, le=50)]


class RecommendationsOut(BaseModel):
    kind: str
    items: list[ProductListItem]


def _svc(session: SessionDep) -> RecommendationService:
    return RecommendationService(session, get_client())


async def _public_product(session: SessionDep, product_id: uuid.UUID) -> Product:
    p = await session.get(Product, product_id)
    if not p or p.status not in (ProductStatus.ACTIVE, ProductStatus.INACTIVE):
        raise NotFoundError("Product not found")
    return p


@router.get("/recommendations", response_model=RecommendationsOut)
async def for_you(
    user: OptionalUser,
    session_id: VisitorSession,
    session: SessionDep,
    limit: Annotated[
        int | None, Query(ge=1, le=50, description="Defaults to the admin's For You setting")
    ] = None,
) -> RecommendationsOut:
    cfg = await get_for_you_settings(session)
    if not cfg.enabled:
        return RecommendationsOut(kind="disabled", items=[])
    limit = limit or cfg.default_limit
    svc = _svc(session)
    ids, kind = await svc.personalized(
        user.id if user else None, owner_key(user.id if user else None, session_id), limit
    )
    return RecommendationsOut(kind=kind, items=await svc.to_items(ids, limit, in_stock_only=True))


@router.get("/recommendations/trending", response_model=RecommendationsOut)
async def trending(session: SessionDep, category: str | None = None, limit: Limit = 12) -> RecommendationsOut:
    svc = _svc(session)
    return RecommendationsOut(
        kind="trending",
        items=await svc.to_items(await svc.trending(category, limit), limit, in_stock_only=True),
    )


@router.get("/recommendations/popular", response_model=RecommendationsOut)
async def popular(session: SessionDep, category: str | None = None, limit: Limit = 12) -> RecommendationsOut:
    svc = _svc(session)
    return RecommendationsOut(
        kind="popular",
        items=await svc.to_items(await svc.popular(category, limit), limit, in_stock_only=True),
    )


@router.get("/recommendations/similar/{product_id}", response_model=RecommendationsOut)
async def similar(product_id: uuid.UUID, session: SessionDep, limit: Limit = 12) -> RecommendationsOut:
    await _public_product(session, product_id)
    svc = _svc(session)
    return RecommendationsOut(
        kind="similar",
        items=await svc.to_items(await svc.similar(product_id, limit), limit, in_stock_only=True),
    )


@router.get("/products/{product_id}/related", response_model=RecommendationsOut)
async def related(product_id: uuid.UUID, session: SessionDep, limit: Limit = 12) -> RecommendationsOut:
    await _public_product(session, product_id)
    svc = _svc(session)
    return RecommendationsOut(
        kind="related",
        items=await svc.to_items(await svc.related(product_id, limit), limit, in_stock_only=True),
    )
