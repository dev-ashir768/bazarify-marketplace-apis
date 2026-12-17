"""Storefronts. A store's products: GET /products/search?store=<slug> (search, facets, sorting)."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, literal, select

from app.core.deps import SessionDep
from app.core.exceptions import NotFoundError
from app.modules.catalog.models import Product, ProductOffer, ProductStatus, ProductVariant
from app.modules.storeorder.models import StoreOrder
from app.modules.stores.models import Store, StoreStatus

router = APIRouter(prefix="/stores", tags=["stores"])


class StoreOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    slug: str
    name: str
    city: str | None
    description: str | None
    logo_url: str | None
    product_count: int = 0


class StorePage(BaseModel):
    items: list[StoreOut]
    total: int
    limit: int
    offset: int


def _product_count() -> Any:
    return (
        select(func.count(func.distinct(ProductVariant.product_id)))
        .join(ProductOffer, ProductOffer.variant_id == ProductVariant.id)
        .join(Product, Product.id == ProductVariant.product_id)
        .where(
            ProductOffer.store_id == Store.id,
            ProductOffer.is_active.is_(True),
            Product.status == ProductStatus.ACTIVE,
        )
        .scalar_subquery()
    )


@router.get("", response_model=StorePage)
async def list_stores(
    session: SessionDep,
    q: Annotated[str | None, Query(max_length=100)] = None,
    city: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 24,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> StorePage:
    count = _product_count()
    # A store with nothing to buy yet (just imported, or all offers inactive) stays off the storefront.
    # Admin's leading stores first (Ranking > Store order), the rest by catalog size.
    lead = func.coalesce(StoreOrder.position, literal(1_000_000))
    query = (
        select(Store, count.label("product_count"))
        .outerjoin(StoreOrder, StoreOrder.slug == Store.slug)
        .where(
            Store.status == StoreStatus.ACTIVE,
            count > 0,
        )
    )
    if q:
        query = query.where(Store.name.ilike(f"%{q.strip()}%"))
    if city:
        query = query.where(func.lower(Store.city) == city.strip().lower())
    total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = await session.execute(query.order_by(lead, count.desc(), Store.name).limit(limit).offset(offset))
    items = [StoreOut.model_validate(s).model_copy(update={"product_count": n}) for s, n in rows]
    return StorePage(items=items, total=total, limit=limit, offset=offset)


@router.get("/{slug}", response_model=StoreOut)
async def get_store(slug: str, session: SessionDep) -> StoreOut:
    row = (
        await session.execute(
            select(Store, _product_count().label("n")).where(
                Store.slug == slug, Store.status == StoreStatus.ACTIVE
            )
        )
    ).first()
    if not row:
        raise NotFoundError("Store not found")
    return StoreOut.model_validate(row[0]).model_copy(update={"product_count": row[1]})
