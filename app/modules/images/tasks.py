"""Image tasks (queue: `images`, separate worker so image work never blocks provider sync)."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import timedelta
from typing import Any

import redis
from sqlalchemy import and_, func, or_, select

from app.core.config import get_settings
from app.core.db import worker_sessionmaker
from app.modules.images.cache import ImageCache, cache_key
from app.modules.images.models import ProductImage
from app.modules.images.service import ImagePipeline, sync_product_images
from app.modules.images.settings import load_image_settings
from app.modules.images.storage.local_fs import get_storage
from app.workers.celery_app import celery_app
from app.workers.dispatch import enqueue_search_index

PREFIX = "app.modules.images.tasks."
REVALIDATE_AFTER_DAYS = 7
LOCK_TTL_S = 300


def _run[T](fn: Callable[[Any], Awaitable[T]]) -> T:
    """Run `fn(session)` in a fresh loop/engine and commit."""

    async def _inner() -> T:
        sm, engine = worker_sessionmaker()
        try:
            async with sm() as s:
                result = await fn(s)
                await s.commit()
                return result
        finally:
            await engine.dispose()

    return asyncio.run(_inner())


def _redis() -> redis.Redis:
    return redis.Redis.from_url(str(get_settings().redis_url), decode_responses=True)


@celery_app.task(  # type: ignore[untyped-decorator]
    name=PREFIX + "process_image", soft_time_limit=120, time_limit=180, acks_late=True
)
def process_image(
    image_id: str,
    variants: list[str] | None = None,
    revalidate: bool = False,
    force: bool = False,
    formats: list[str] | None = None,
) -> str:
    lock = _redis().lock(f"images:lock:{image_id}", timeout=LOCK_TTL_S, blocking=False)
    if not lock.acquire():
        return "locked"  # another worker is on it; idempotent anyway
    try:

        async def _go(s: Any) -> tuple[str, uuid.UUID | None]:
            pipeline = ImagePipeline(s, get_storage(), await load_image_settings(s))
            img = await pipeline.process(
                uuid.UUID(image_id), variants, revalidate=revalidate, force=force, formats=formats or ["webp"]
            )
            if img is None:
                return "missing", None
            return img.quality_status.value, img.product_id

        status, product_id = _run(_go)
        if product_id is not None:
            enqueue_search_index([product_id])  # listing image URL may have changed
        return str(status)
    finally:
        lock.release()


@celery_app.task(name=PREFIX + "sync_product_images")  # type: ignore[untyped-decorator]
def sync_product_images_task(product_ids: list[str]) -> int:
    async def _go(s: Any) -> list[uuid.UUID]:
        return await sync_product_images(s, [uuid.UUID(p) for p in product_ids])

    ids = _run(_go)
    for iid in ids:
        process_image.delay(str(iid))
    return len(ids)


@celery_app.task(name=PREFIX + "cleanup_cache")  # type: ignore[untyped-decorator]
def cleanup_cache(clear_all: bool = False) -> dict[str, int]:
    async def _go(s: Any) -> dict[str, int]:
        result = await ImageCache(s, get_storage(), await load_image_settings(s)).cleanup(clear_all=clear_all)
        return asdict(result)

    return _run(_go)


@celery_app.task(name=PREFIX + "revalidate_images")  # type: ignore[untyped-decorator]
def revalidate_images(limit: int = 500) -> int:
    """Periodically re-check provider URLs (conditional GET) to catch changed/expired images."""

    async def _go(s: Any) -> list[uuid.UUID]:
        from sqlalchemy import text

        from app.modules.images.models import ProcessingStatus

        cutoff = func.now() - text(f"interval '{REVALIDATE_AFTER_DAYS} days'")
        rows = await s.scalars(
            select(ProductImage.id)
            .where(
                ProductImage.is_active.is_(True),
                or_(
                    ProductImage.last_checked_at.is_(None),
                    ProductImage.last_checked_at < cutoff,
                    # A failed download is often temporary (vendor timeout/5xx, a fixed link): retry daily
                    # instead of waiting a week.
                    and_(
                        ProductImage.processing_status == ProcessingStatus.FAILED,
                        ProductImage.updated_at < func.now() - timedelta(days=1),
                    ),
                ),
            )
            .order_by(ProductImage.last_checked_at.asc().nulls_first())
            .limit(limit)
        )
        return list(rows)

    ids = _run(_go)
    for iid in ids:
        process_image.delay(str(iid), revalidate=True)
    return len(ids)


@celery_app.task(name=PREFIX + "warm_shelf_images")  # type: ignore[untyped-decorator]
def warm_shelf_images(limit: int = 500) -> int:
    """Make sure every image a shopper can see has its small/medium copies ready, so the
    storefront never falls back to the vendor's full-size original. Primary images first;
    queues at most `limit` per run (the hourly schedule catches up on the rest)."""

    async def _go(s: Any) -> list[str]:
        return await find_cold_shelf_images(s, limit)

    ids = _run(_go)
    for iid in ids:
        process_image.delay(iid, formats=["webp", "avif"])
    return len(ids)


async def find_cold_shelf_images(s: Any, limit: int) -> list[str]:
    """Active images of live products that are missing any eager variant (WebP, and AVIF if on)."""
    from app.modules.catalog.models import Product, ProductStatus
    from app.modules.images.models import ProcessingStatus
    from app.modules.images.service import UNUSABLE

    settings = await load_image_settings(s)
    cache = ImageCache(s, get_storage(), settings)
    fmts = ["webp", "avif"] if settings.avif_enabled else ["webp"]
    rows = (
        await s.execute(
            select(
                ProductImage.id,
                ProductImage.content_hash,
                ProductImage.processing_status,
                ProductImage.available_variants,
            )
            .join(Product, Product.id == ProductImage.product_id)
            .where(
                ProductImage.is_active.is_(True),
                Product.status == ProductStatus.ACTIVE,
                ProductImage.quality_status.not_in(UNUSABLE),
                # In-flight work is left alone unless it looks stuck (queued an hour ago, never done).
                or_(
                    ProductImage.processing_status.not_in(
                        (ProcessingStatus.PENDING, ProcessingStatus.PROCESSING)
                    ),
                    ProductImage.updated_at < func.now() - timedelta(hours=1),
                ),
            )
            .order_by(ProductImage.is_primary.desc(), ProductImage.sort_order, ProductImage.id)
        )
    ).all()
    cold: list[str] = []
    chunk: list[tuple[str, list[str]]] = []

    async def flush() -> None:
        keys = [k for _, ks in chunk for k in ks]
        missing = await cache.missing_shelf_keys(keys)
        cold.extend(iid for iid, ks in chunk if any(k in missing for k in ks))
        chunk.clear()

    for r in rows:
        if len(cold) >= limit:
            break
        if not r.content_hash:  # never processed
            cold.append(str(r.id))
            continue
        # Only variants this image can have (never upscaled); none listed = all eager ones.
        variants = [
            v for v in settings.eager_variants if not r.available_variants or v in r.available_variants
        ]
        chunk.append((str(r.id), [cache_key(r.content_hash, v, settings, f) for v in variants for f in fmts]))
        if len(chunk) >= 500:
            await flush()
    if chunk and len(cold) < limit:
        await flush()
    return cold[:limit]
