"""Store order for browsing (admin portal): pick which stores lead the home page and category pages."""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.deps import SessionDep, require_permission
from app.core.website_cache import CATALOG, notify_website_revalidate
from app.modules.storeorder.service import save_store_order, store_order
from app.modules.stores.models import Store
from app.modules.users.models import User

router = APIRouter(prefix="/admin/store-order", tags=["admin: store order"])

CanRead = Annotated[User, Depends(require_permission("catalog:read"))]
CanManage = Annotated[User, Depends(require_permission("catalog:manage"))]


class StoreRef(BaseModel):
    slug: str
    name: str


class StoreOrderOut(BaseModel):
    ordered: list[StoreRef]  # leading stores, in order
    others: list[StoreRef]  # everyone else (normal ranking)


class StoreOrderIn(BaseModel):
    slugs: list[str] = Field(max_length=100)


async def _out(session: SessionDep) -> StoreOrderOut:
    stores = {s.slug: StoreRef(slug=s.slug, name=s.name) for s in await session.scalars(select(Store))}
    order = [slug for slug in await store_order(session) if slug in stores]
    rest = sorted((s for slug, s in stores.items() if slug not in order), key=lambda s: s.name.lower())
    return StoreOrderOut(ordered=[stores[s] for s in order], others=rest)


@router.get("", response_model=StoreOrderOut)
async def get_store_order(_: CanRead, session: SessionDep) -> StoreOrderOut:
    return await _out(session)


@router.put("", response_model=StoreOrderOut)
async def put_store_order(data: StoreOrderIn, _: CanManage, session: SessionDep) -> StoreOrderOut:
    await save_store_order(session, data.slugs)
    await session.commit()
    notify_website_revalidate([CATALOG])
    return await _out(session)
