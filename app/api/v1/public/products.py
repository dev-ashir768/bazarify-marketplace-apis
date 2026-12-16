from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Query

from app.core.deps import SessionDep
from app.modules.catalog.repository import CatalogRepository, ProductSort
from app.modules.catalog.schemas import CategoryWithCount, OfferOut, Page, ProductDetail, ProductListItem
from app.modules.catalog.service import CatalogService

router = APIRouter(tags=["catalog"])


def _svc(session: SessionDep) -> CatalogService:
    return CatalogService(CatalogRepository(session))


@router.get("/products", response_model=Page[ProductListItem])
async def list_products(
    session: SessionDep,
    q: Annotated[str | None, Query(max_length=200)] = None,
    category: Annotated[str | None, Query(description="Category path, e.g. electronics/audio")] = None,
    min_price: Annotated[Decimal | None, Query(ge=0)] = None,
    max_price: Annotated[Decimal | None, Query(ge=0)] = None,
    in_stock: bool | None = None,
    sort: ProductSort = "newest",
    limit: Annotated[int, Query(ge=1, le=100)] = 24,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[ProductListItem]:
    return await _svc(session).list_public(
        q=q,
        category=category,
        min_price=min_price,
        max_price=max_price,
        in_stock=in_stock,
        sort=sort,
        limit=limit,
        offset=offset,
    )


@router.get("/products/{id_or_slug}", response_model=ProductDetail)
async def get_product(id_or_slug: str, session: SessionDep) -> ProductDetail:
    return await _svc(session).get_public(id_or_slug)


@router.get("/products/{id_or_slug}/offers", response_model=list[OfferOut])
async def get_product_offers(id_or_slug: str, session: SessionDep) -> list[OfferOut]:
    return await _svc(session).public_offers(id_or_slug)


@router.get("/categories", response_model=list[CategoryWithCount])
async def list_categories(
    session: SessionDep,
    only_with_products: Annotated[
        bool, Query(description="Storefront mode: hide categories nobody can buy from yet")
    ] = False,
) -> list[CategoryWithCount]:
    return list(await _svc(session).categories(only_with_products=only_with_products))
