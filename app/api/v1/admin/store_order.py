"""Store order for browsing (admin portal): pick which stores lead the home page and category pages,
and optionally which of a store's products lead within it."""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.deps import SessionDep, require_permission
from app.core.website_cache import CATALOG, notify_website_revalidate
from app.modules.storeorder.service import lineup, product_titles, save_store_order
from app.modules.stores.models import Store
from app.modules.users.models import User

router = APIRouter(prefix="/admin/store-order", tags=["admin: store order"])

CanRead = Annotated[User, Depends(require_permission("catalog:read"))]
CanManage = Annotated[User, Depends(require_permission("catalog:manage"))]


class FeaturedProduct(BaseModel):
    id: str
    title: str


class OrderedStore(BaseModel):
    id: str
    slug: str
    name: str
    featured: list[FeaturedProduct]


class StoreRef(BaseModel):
    id: str
    slug: str
    name: str


class StoreOrderOut(BaseModel):
    ordered: list[OrderedStore]  # leading stores, in order
    others: list[StoreRef]  # everyone else (normal ranking)


class StoreOrderEntry(BaseModel):
    slug: str
    products: list[str] = Field(default_factory=list, max_length=30)  # featured product ids


class StoreOrderIn(BaseModel):
    stores: list[StoreOrderEntry] = Field(max_length=100)


async def _out(session: SessionDep) -> StoreOrderOut:
    stores = {s.slug: s for s in await session.scalars(select(Store))}
    current = await lineup(session)
    order = [slug for slug in current.order if slug in stores]
    titles = await product_titles(session, {i for slug in order for i in current.featured.get(slug, [])})
    ordered = [
        OrderedStore(
            id=str(stores[slug].id),
            slug=slug,
            name=stores[slug].name,
            featured=[
                FeaturedProduct(id=i, title=titles[i]) for i in current.featured.get(slug, []) if i in titles
            ],
        )
        for slug in order
    ]
    rest = sorted((s for slug, s in stores.items() if slug not in order), key=lambda s: s.name.lower())
    return StoreOrderOut(
        ordered=ordered, others=[StoreRef(id=str(s.id), slug=s.slug, name=s.name) for s in rest]
    )


@router.get("", response_model=StoreOrderOut)
async def get_store_order(_: CanRead, session: SessionDep) -> StoreOrderOut:
    return await _out(session)


@router.put("", response_model=StoreOrderOut)
async def put_store_order(data: StoreOrderIn, _: CanManage, session: SessionDep) -> StoreOrderOut:
    await save_store_order(session, [(e.slug, e.products) for e in data.stores])
    await session.commit()
    notify_website_revalidate([CATALOG])
    return await _out(session)
