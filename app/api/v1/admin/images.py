import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select, update

from app.core.deps import SessionDep, require_permission
from app.core.exceptions import AppError, NotFoundError
from app.core.website_cache import CATALOG, PRODUCT, notify_website_revalidate
from app.modules.catalog.models import Product
from app.modules.images.cache import ImageCache
from app.modules.images.models import BROKEN_QUALITY, ProcessingStatus, ProductImage, QualityStatus
from app.modules.images.schemas import (
    CacheCleanupIn,
    ImageAdminOut,
    ImageAdminUpdate,
    ImageOrderIn,
    Page,
)
from app.modules.images.settings import (
    ImageSettings,
    ImageSettingsUpdate,
    load_image_settings,
    update_image_settings,
)
from app.modules.images.storage.local_fs import get_storage
from app.modules.users.models import User
from app.workers.celery_app import celery_app
from app.workers.dispatch import enqueue_search_index

router = APIRouter(prefix="/admin", tags=["admin: images"])

CanRead = Annotated[User, Depends(require_permission("images:read"))]
CanManage = Annotated[User, Depends(require_permission("images:manage"))]
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]
TASKS = "app.modules.images.tasks."


# Static paths first so they aren't captured by /images/{image_id}.
@router.get("/images/settings", response_model=ImageSettings)
async def get_image_settings(_: CanRead, session: SessionDep) -> ImageSettings:
    return await load_image_settings(session)


@router.put("/images/settings", response_model=ImageSettings)
async def put_image_settings(data: ImageSettingsUpdate, _: CanManage, session: SessionDep) -> ImageSettings:
    try:
        return await update_image_settings(session, data)
    except ValueError as exc:
        raise AppError(str(exc)) from None


@router.get("/images/cache/stats")
async def cache_stats(_: CanRead, session: SessionDep) -> dict[str, Any]:
    return await ImageCache(session, get_storage(), await load_image_settings(session)).stats()


@router.post("/images/cache/cleanup", status_code=status.HTTP_202_ACCEPTED)
async def cache_cleanup(data: CacheCleanupIn, _: CanManage) -> dict[str, str]:
    task = celery_app.send_task(TASKS + "cleanup_cache", kwargs={"clear_all": data.clear_all})
    return {"task_id": task.id}


def _filtered(
    q: Any,
    product_id: uuid.UUID | None,
    quality_status: QualityStatus | None,
    processing_status: ProcessingStatus | None,
    include_inactive: bool,
    broken: bool = False,
) -> Any:
    """The image list's filters (shared by the list and bulk re-process)."""
    if broken:
        q = q.where(ProductImage.quality_status.in_(BROKEN_QUALITY))
    if product_id:
        q = q.where(ProductImage.product_id == product_id)
    if quality_status:
        q = q.where(ProductImage.quality_status == quality_status)
    if processing_status:
        q = q.where(ProductImage.processing_status == processing_status)
    if not include_inactive:
        q = q.where(ProductImage.is_active.is_(True))
    return q


MAX_BULK_REPROCESS = 5000


class BulkReprocessIn(BaseModel):
    """Either `image_ids`, or `all_matching` with the same filters as the list."""

    image_ids: list[uuid.UUID] | None = Field(default=None, min_length=1, max_length=500)
    all_matching: bool = False
    product_id: uuid.UUID | None = None
    quality_status: QualityStatus | None = None
    processing_status: ProcessingStatus | None = None
    include_inactive: bool = False
    broken: bool = False  # invalid, inaccessible or failed: the dashboard's "Broken images"

    @model_validator(mode="after")
    def _one_target(self) -> "BulkReprocessIn":
        if bool(self.image_ids) == self.all_matching:
            raise ValueError("Send either image_ids or all_matching=true")
        return self


@router.post("/images/reprocess", status_code=status.HTTP_202_ACCEPTED)
async def reprocess_images(data: BulkReprocessIn, _: CanManage, session: SessionDep) -> dict[str, int]:
    """Download and check many images again (e.g. every "Inaccessible" one after a vendor fixed
    their links). Queued on the images worker; the list shows them as processing meanwhile."""
    q = update(ProductImage)
    if data.image_ids:
        q = q.where(ProductImage.id.in_(data.image_ids))
    else:
        q = _filtered(
            q,
            data.product_id,
            data.quality_status,
            data.processing_status,
            data.include_inactive,
            data.broken,
        )
        count = await session.scalar(
            select(func.count()).select_from(
                _filtered(
                    select(ProductImage.id),
                    data.product_id,
                    data.quality_status,
                    data.processing_status,
                    data.include_inactive,
                    data.broken,
                ).subquery()
            )
        )
        if (count or 0) > MAX_BULK_REPROCESS:
            raise AppError(
                f"{count} images match; re-process at most {MAX_BULK_REPROCESS} at once. Narrow the filters."
            )
    rows = await session.execute(
        q.values(processing_status=ProcessingStatus.PENDING)
        .returning(ProductImage.id)
        .execution_options(synchronize_session=False)
    )
    ids = [str(r[0]) for r in rows]
    await session.commit()
    for image_id in ids:
        celery_app.send_task(TASKS + "process_image", args=[image_id], kwargs={"force": True})
    return {"queued": len(ids)}


class ProblemReason(BaseModel):
    reason: str  # the stored error text, shortened
    count: int
    hosts: list[str]  # where those images are hosted (top few)


@router.get("/images/problems", response_model=list[ProblemReason])
async def image_problems(_: CanRead, session: SessionDep) -> list[ProblemReason]:
    """Why images are broken, grouped (e.g. "HTTP 404" x 14), so the fix is clear before opening any."""
    reason = func.left(func.coalesce(ProductImage.error_message, "unknown"), 80)
    host = func.split_part(func.split_part(ProductImage.provider_image_url, "/", 3), ":", 1)
    rows = (
        await session.execute(
            select(
                reason.label("reason"),
                func.count().label("n"),
                func.array_agg(func.distinct(host)).label("hosts"),
            )
            .where(ProductImage.is_active.is_(True), ProductImage.quality_status.in_(BROKEN_QUALITY))
            .group_by(reason)
            .order_by(func.count().desc())
            .limit(12)
        )
    ).all()
    return [
        ProblemReason(reason=r.reason, count=r.n, hosts=sorted(h for h in r.hosts if h)[:3]) for r in rows
    ]


@router.get("/images", response_model=Page[ImageAdminOut])
async def list_images(
    _: CanRead,
    session: SessionDep,
    product_id: uuid.UUID | None = None,
    quality_status: QualityStatus | None = None,
    processing_status: ProcessingStatus | None = None,
    include_inactive: bool = False,
    broken: bool = False,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[ImageAdminOut]:
    q = _filtered(
        select(ProductImage), product_id, quality_status, processing_status, include_inactive, broken
    )
    total = await session.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = await session.scalars(
        q.order_by(ProductImage.product_id, ProductImage.sort_order).limit(limit).offset(offset)
    )
    return Page(
        items=[ImageAdminOut.model_validate(r) for r in rows], total=total, limit=limit, offset=offset
    )


async def _get(session: SessionDep, image_id: uuid.UUID) -> ProductImage:
    img = await session.get(ProductImage, image_id)
    if not img:
        raise NotFoundError("Image not found")
    return img


@router.get("/images/{image_id}", response_model=ImageAdminOut)
async def get_image(image_id: uuid.UUID, _: CanRead, session: SessionDep) -> ImageAdminOut:
    return ImageAdminOut.model_validate(await _get(session, image_id))


@router.patch("/images/{image_id}", response_model=ImageAdminOut)
async def update_image(
    image_id: uuid.UUID, data: ImageAdminUpdate, _: CanManage, session: SessionDep
) -> ImageAdminOut:
    img = await _get(session, image_id)
    if data.alt_text is not None:
        img.alt_text = data.alt_text
    if data.is_primary:
        await session.execute(
            update(ProductImage).where(ProductImage.product_id == img.product_id).values(is_primary=False)
        )
        img.is_primary = True
    elif data.is_primary is False:
        img.is_primary = False
    await session.flush()
    await session.refresh(img)
    out = ImageAdminOut.model_validate(img)
    await session.commit()
    enqueue_search_index([img.product_id])
    notify_website_revalidate([CATALOG, PRODUCT])
    return out


@router.post("/images/{image_id}/reprocess", status_code=status.HTTP_202_ACCEPTED)
async def reprocess_image(image_id: uuid.UUID, _: CanManage, session: SessionDep) -> dict[str, str]:
    img = await _get(session, image_id)
    img.processing_status = ProcessingStatus.PENDING
    await session.commit()
    task = celery_app.send_task(TASKS + "process_image", args=[str(img.id)], kwargs={"force": True})
    return {"task_id": task.id}


@router.put("/products/{product_id}/images/order", response_model=list[ImageAdminOut])
async def reorder_images(
    product_id: uuid.UUID, data: ImageOrderIn, _: CanManage, session: SessionDep
) -> list[ImageAdminOut]:
    if not await session.get(Product, product_id):
        raise NotFoundError("Product not found")
    images = {
        i.id: i
        for i in await session.scalars(select(ProductImage).where(ProductImage.product_id == product_id))
    }
    if len(set(data.image_ids)) != len(data.image_ids) or not set(data.image_ids) <= images.keys():
        raise AppError("image_ids must be unique images of this product")
    # Listed images first in the given order; the rest keep their relative order after them.
    rest = sorted((i for i in images.values() if i.id not in set(data.image_ids)), key=lambda i: i.sort_order)
    for pos, img in enumerate([images[i] for i in data.image_ids] + rest):
        img.sort_order = pos
    await session.flush()
    out = [ImageAdminOut.model_validate(i) for i in sorted(images.values(), key=lambda i: i.sort_order)]
    await session.commit()
    enqueue_search_index([product_id])
    notify_website_revalidate([CATALOG, PRODUCT])
    return out
