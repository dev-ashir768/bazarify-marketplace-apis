import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.core.deps import SessionDep, require_permission
from app.core.exceptions import NotFoundError
from app.core.website_cache import CATALOG, CATEGORIES, PRODUCT, STORES, notify_website_revalidate
from app.modules.catalog.models import Category
from app.modules.stores.models import ProviderStoreMapping, Store, StoreStatus
from app.modules.stores.service import (
    apply_default_category,
    set_hidden,
)
from app.modules.users.models import User
from app.workers.dispatch import enqueue_search_index

router = APIRouter(prefix="/admin/stores", tags=["admin: stores"])

CanRead = Annotated[User, Depends(require_permission("catalog:read"))]
CanManage = Annotated[User, Depends(require_permission("catalog:manage"))]
EDITABLE = ("name", "city", "description", "logo_url")


class AdminStoreOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    slug: str
    name: str
    city: str | None
    description: str | None
    logo_url: str | None
    status: StoreStatus
    locked_fields: list[str]
    default_category_id: uuid.UUID | None = None
    provider_id: uuid.UUID | None = None
    external_store_id: str | None = None
    listed_by_provider: bool = False


class StoreUpdate(BaseModel):
    """Edited fields become locked: provider sync won't overwrite them."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    city: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=2000)
    logo_url: str | None = Field(default=None, max_length=2048)
    hidden: bool | None = None  # hide/unhide: its products disappear/return everywhere
    # Category for its products that have none set by hand (null clears it). Applied right away.
    default_category_id: uuid.UUID | None = None


class Page(BaseModel):
    items: list[AdminStoreOut]
    total: int
    limit: int
    offset: int


async def _out(session: SessionDep, store: Store) -> AdminStoreOut:
    m = await session.scalar(select(ProviderStoreMapping).where(ProviderStoreMapping.store_id == store.id))
    return AdminStoreOut.model_validate(store).model_copy(
        update={
            "provider_id": m.provider_id if m else None,
            "external_store_id": m.external_store_id if m else None,
            "listed_by_provider": bool(m and m.is_present),
        }
    )


@router.get("", response_model=Page)
async def list_stores(
    _: CanRead,
    session: SessionDep,
    status: StoreStatus | None = None,
    provider_id: uuid.UUID | None = None,
    q: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page:
    query = select(Store)
    if status:
        query = query.where(Store.status == status)
    if provider_id:
        query = query.where(
            Store.id.in_(
                select(ProviderStoreMapping.store_id).where(ProviderStoreMapping.provider_id == provider_id)
            )
        )
    if q:
        query = query.where(Store.name.ilike(f"%{q.strip()}%"))
    total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = list(await session.scalars(query.order_by(Store.name).limit(limit).offset(offset)))
    return Page(items=[await _out(session, s) for s in rows], total=total, limit=limit, offset=offset)


@router.patch("/{store_id}", response_model=AdminStoreOut)
async def update_store(
    store_id: uuid.UUID, data: StoreUpdate, _: CanManage, session: SessionDep
) -> AdminStoreOut:
    store = await session.get(Store, store_id)
    if not store:
        raise NotFoundError("Store not found")
    changes = data.model_dump(exclude_unset=True, exclude={"hidden", "default_category_id"})
    locked = set(store.locked_fields or [])
    for key, value in changes.items():
        if key in EDITABLE:
            setattr(store, key, value)
            locked.add(key)
    store.locked_fields = sorted(locked)
    touched: set[uuid.UUID] = set()
    category_patched = False
    if data.hidden is not None:
        touched = await set_hidden(session, store, data.hidden)
    if "default_category_id" in data.model_fields_set:
        # Re-apply even when the value is unchanged so a re-save fills products that were
        # still uncategorized / missing from the search index after a partial apply.
        if data.default_category_id and not await session.get(Category, data.default_category_id):
            raise NotFoundError("Category not found")
        previous = store.default_category_id
        store.default_category_id = data.default_category_id
        await session.flush()
        touched |= await apply_default_category(session, store, previous)
        category_patched = True
    await session.flush()
    out = await _out(session, store)
    await session.commit()
    enqueue_search_index(touched)
    # Store strip is hours-cached; category changes must bust catalog + category picker caches.
    tags = [STORES]
    if data.hidden is not None or touched or category_patched:
        tags.extend([CATALOG, PRODUCT, CATEGORIES])
    notify_website_revalidate(tags)
    return out
