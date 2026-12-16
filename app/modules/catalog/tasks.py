"""Celery tasks for the catalog (queue: `sync`)."""

import asyncio
import uuid

from sqlalchemy import or_, select

from app.core.db import worker_sessionmaker
from app.core.website_cache import CATALOG, CATEGORIES, PRODUCT, STORES, notify_website_revalidate
from app.modules.catalog.normalizer import Normalizer, NormalizeStats
from app.modules.providers import adapters as _adapters  # noqa: F401 - registers adapters
from app.modules.providers.models import ProviderRawProduct
from app.workers.celery_app import celery_app
from app.workers.dispatch import enqueue_search_index

NORMALIZE_TASK = "app.modules.catalog.tasks.normalize_provider"
SYNC_IMAGES_TASK = "app.modules.images.tasks.sync_product_images"
IMAGE_SYNC_CHUNK = 200


@celery_app.task(name=NORMALIZE_TASK)  # type: ignore[untyped-decorator]
def normalize_provider(provider_id: str) -> dict[str, int]:
    async def _run() -> NormalizeStats:
        sm, engine = worker_sessionmaker()
        try:
            return await Normalizer(sm).run(uuid.UUID(provider_id))
        finally:
            await engine.dispose()

    stats = asyncio.run(_run())
    # Hand touched products to the image pipeline (queue: images). By name -> no import coupling.
    touched = [str(p) for p in stats.touched_products]
    for i in range(0, len(touched), IMAGE_SYNC_CHUNK):
        celery_app.send_task(SYNC_IMAGES_TASK, args=[touched[i : i + IMAGE_SYNC_CHUNK]])
    enqueue_search_index(touched)
    if touched:
        # STORES too: a store imported for the first time shows up right away.
        notify_website_revalidate([CATALOG, PRODUCT, CATEGORIES, STORES])
    return stats.as_dict()


@celery_app.task(name="app.modules.catalog.tasks.normalize_pending")  # type: ignore[untyped-decorator]
def normalize_pending() -> int:
    """Safety net: normalizes any provider that still has unconsumed raw rows."""

    async def _providers() -> list[uuid.UUID]:
        sm, engine = worker_sessionmaker()
        try:
            async with sm() as s:
                rows = await s.scalars(
                    select(ProviderRawProduct.provider_id)
                    .where(
                        or_(
                            ProviderRawProduct.normalized_hash.is_distinct_from(
                                ProviderRawProduct.payload_hash
                            ),
                            ProviderRawProduct.normalized_present.is_distinct_from(
                                ProviderRawProduct.is_present
                            ),
                        )
                    )
                    .distinct()
                )
                return list(rows)
        finally:
            await engine.dispose()

    ids = asyncio.run(_providers())
    for pid in ids:
        normalize_provider.delay(str(pid))
    return len(ids)
