import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.deps import SessionDep, require_permission
from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.core.text import slugify
from app.core.website_cache import CATALOG, CATEGORIES, PRODUCT, notify_website_revalidate
from app.modules.catalog.models import Category, MatchStatus, Product, ProductStatus
from app.modules.catalog.repository import CatalogRepository
from app.modules.catalog.schemas import (
    AdminProductDetail,
    AdminProductItem,
    CategoryOut,
    MatchCandidateDetail,
    OfferHistoryOut,
    OfferMappingOut,
    Page,
    PricePoint,
    ProductAdminUpdate,
    StockPoint,
)
from app.modules.catalog.service import CatalogService
from app.modules.users.models import User
from app.workers.celery_app import celery_app
from app.workers.dispatch import enqueue_search_index

SYNC_IMAGES_TASK = "app.modules.images.tasks.sync_product_images"

router = APIRouter(prefix="/admin", tags=["admin: catalog"])

CanRead = Annotated[User, Depends(require_permission("catalog:read"))]
CanManage = Annotated[User, Depends(require_permission("catalog:manage"))]
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]


def _svc(session: SessionDep) -> CatalogService:
    return CatalogService(CatalogRepository(session))


@router.get("/products", response_model=Page[AdminProductItem])
async def list_products(
    _: CanRead,
    session: SessionDep,
    status: ProductStatus | None = None,
    q: str | None = None,
    provider_id: uuid.UUID | None = None,
    store_id: uuid.UUID | None = None,
    category_id: uuid.UUID | None = None,
    uncategorized: bool = False,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[AdminProductItem]:
    return await _svc(session).list_admin(
        status=status, q=q, provider_id=provider_id, store_id=store_id, category_id=category_id,
        uncategorized=uncategorized, limit=limit, offset=offset,
    )  # fmt: skip


class BulkCategoryIn(BaseModel):
    product_ids: list[uuid.UUID] = Field(min_length=1, max_length=500)
    category_id: uuid.UUID | None  # None = back to automatic (the store's default category)


class BulkResult(BaseModel):
    updated: int


@router.post("/products/bulk-category", response_model=BulkResult)
async def bulk_category(data: BulkCategoryIn, _: CanManage, session: SessionDep) -> BulkResult:
    """Put many products in one category at once. They stay there: sync and store default
    categories no longer change them (until reset with category_id null)."""
    ids = await _svc(session).bulk_set_category(data.product_ids, data.category_id)
    await session.commit()
    enqueue_search_index(ids)
    notify_website_revalidate([CATALOG, PRODUCT])
    return BulkResult(updated=len(ids))


@router.get("/products/{product_id}", response_model=AdminProductDetail)
async def get_product(product_id: uuid.UUID, _: CanRead, session: SessionDep) -> AdminProductDetail:
    return await _svc(session).get_admin(product_id)


@router.patch("/products/{product_id}", response_model=AdminProductItem)
async def update_product(
    product_id: uuid.UUID, data: ProductAdminUpdate, _: CanManage, session: SessionDep
) -> AdminProductItem:
    out = await _svc(session).update_admin(product_id, data)
    await session.commit()
    enqueue_search_index([product_id])
    notify_website_revalidate([CATALOG, PRODUCT])
    return out


@router.get("/product-mappings", response_model=Page[OfferMappingOut])
async def list_mappings(
    _: CanRead,
    session: SessionDep,
    provider_id: uuid.UUID | None = None,
    product_id: uuid.UUID | None = None,
    is_active: bool | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[OfferMappingOut]:
    rows, total = await CatalogRepository(session).list_offers(
        provider_id=provider_id, product_id=product_id, is_active=is_active, limit=limit, offset=offset
    )
    items = [OfferMappingOut.from_orm_with(o, product_id=pid) for o, pid in rows]
    return Page(items=items, total=total, limit=limit, offset=offset)


@router.get("/offers/{offer_id}/history", response_model=OfferHistoryOut)
async def offer_history(
    offer_id: uuid.UUID, _: CanRead, session: SessionDep, limit: Limit = 100
) -> OfferHistoryOut:
    repo = CatalogRepository(session)
    if not await repo.get_offer(offer_id):
        raise NotFoundError("Offer not found")
    return OfferHistoryOut(
        prices=[PricePoint.model_validate(r) for r in await repo.price_history(offer_id, limit)],
        inventory=[StockPoint.model_validate(r) for r in await repo.inventory_history(offer_id, limit)],
    )


@router.get("/match-candidates", response_model=Page[MatchCandidateDetail])
async def list_match_candidates(
    _: CanRead,
    session: SessionDep,
    status: MatchStatus | None = MatchStatus.PENDING,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[MatchCandidateDetail]:
    return await _svc(session).review_candidates(status, limit, offset)


@router.post("/match-candidates/{candidate_id}/approve", response_model=MatchCandidateDetail)
async def approve_match(
    candidate_id: uuid.UUID, user: CanManage, session: SessionDep
) -> MatchCandidateDetail:
    out = await _svc(session).approve_candidate(candidate_id, user.id)
    await session.commit()
    enqueue_search_index([out.source_product.id, out.target_product.id])
    celery_app.send_task(SYNC_IMAGES_TASK, args=[[str(out.target_product.id)]])  # moved offer's images
    notify_website_revalidate([CATALOG, PRODUCT])
    return out


@router.post("/match-candidates/{candidate_id}/reject", response_model=MatchCandidateDetail)
async def reject_match(candidate_id: uuid.UUID, user: CanManage, session: SessionDep) -> MatchCandidateDetail:
    return await _svc(session).reject_candidate(candidate_id, user.id)


# Categories -----------------------------------------------------------
class NameIn(BaseModel):
    name: str = Field(min_length=1, max_length=150)


class CategoryIn(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    parent_id: uuid.UUID | None = None  # None = top level


@router.post("/categories", response_model=CategoryOut, status_code=201)
async def create_category(data: CategoryIn, _: CanManage, session: SessionDep) -> CategoryOut:
    """Admin-made category. Its slug/path is fixed from the name now; renaming changes only the
    display name."""
    name = " ".join(data.name.split())
    slug = slugify(name)
    if not slug:
        raise AppError("Name needs letters or numbers")
    parent = await session.get(Category, data.parent_id) if data.parent_id else None
    if data.parent_id and not parent:
        raise NotFoundError("Parent category not found")
    path = f"{parent.path}/{slug}" if parent else slug
    if await session.scalar(select(Category.id).where(Category.path == path)):
        raise ConflictError(f"'{name}' already exists there")
    category = Category(
        id=uuid.uuid4(), name=name, slug=slug, path=path, parent_id=parent.id if parent else None
    )
    session.add(category)
    await session.flush()
    out = CategoryOut.model_validate(category)
    await session.commit()
    notify_website_revalidate([CATEGORIES])
    return out


@router.delete("/categories/{category_id}", status_code=204)
async def delete_category(category_id: uuid.UUID, _: CanManage, session: SessionDep) -> None:
    """Only a category without subcategories. Its products become uncategorized and go back to
    automatic (their store's default category on the next sync); stores using it as default lose it."""
    category = await session.get(Category, category_id)
    if not category:
        raise NotFoundError("Category not found")
    if await session.scalar(select(Category.id).where(Category.parent_id == category_id).limit(1)):
        raise ConflictError("Delete or move its subcategories first")
    products = list(await session.scalars(select(Product).where(Product.category_id == category_id)))
    for p in products:
        p.category_id = None
        p.locked_fields = sorted(set(p.locked_fields or []) - {"category_id"})
    await session.flush()
    await session.delete(category)
    await session.commit()
    enqueue_search_index([p.id for p in products])
    notify_website_revalidate([CATEGORIES, CATALOG, PRODUCT])


@router.patch("/categories/{category_id}", response_model=CategoryOut)
async def rename_category(
    category_id: uuid.UUID, data: NameIn, _: CanManage, session: SessionDep
) -> CategoryOut:
    """Display name only; slug/path stay stable so links, filters and ranking rules keep working."""
    category = await session.get(Category, category_id)
    if not category:
        raise NotFoundError("Category not found")
    category.name = data.name.strip()
    await session.flush()
    out = CategoryOut.model_validate(category)
    paths = select(Category.id).where(
        (Category.path == category.path) | Category.path.startswith(category.path + "/")
    )
    ids = list(await session.scalars(select(Product.id).where(Product.category_id.in_(paths))))
    await session.commit()
    enqueue_search_index(ids)
    notify_website_revalidate([CATEGORIES, CATALOG])
    return out
