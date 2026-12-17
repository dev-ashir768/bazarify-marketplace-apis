"""Image delivery (SRS 8.9).

Cache hit  -> optimized image from the VPS cache (long browser caching, ETag).
Format     -> AVIF when the browser's Accept header allows it and it's cached, else WebP. AVIF is
              built on demand: the first AVIF-capable request gets WebP and queues the AVIF copy.
              Responses carry `Vary: Accept` so CDNs/browsers keep the two apart.
Cache miss -> queue generation and, meanwhile, redirect to the provider's original URL;
              if the source is unusable, serve a neutral fallback image.
"""

import io
import uuid
from functools import cache

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from PIL import Image, ImageDraw

from app.core.deps import SessionDep
from app.core.exceptions import NotFoundError
from app.core.redis import get_redis
from app.modules.images.cache import ImageCache, record_hit, touch_image_access
from app.modules.images.models import ImageCacheEntry, ProductImage, QualityStatus
from app.modules.images.processing import MEDIA_TYPES
from app.modules.images.schemas import ImageMetadataOut, media_url
from app.modules.images.service import UNUSABLE, pick_variant
from app.modules.images.settings import load_image_settings
from app.modules.images.storage.local_fs import get_storage
from app.workers.celery_app import celery_app

router = APIRouter(prefix="/media", tags=["media"])

PROCESS_TASK = "app.modules.images.tasks.process_image"
HIT_CACHE_CONTROL = "public, max-age=604800, stale-while-revalidate=86400"
VARY = {"Vary": "Accept"}


def accepts_avif(accept: str | None) -> bool:
    """True if the Accept header lists image/avif with a non-zero q-value."""
    for part in (accept or "").lower().split(","):
        media, *params = (x.strip() for x in part.split(";"))
        if media == "image/avif":
            return not any(p.replace(" ", "") in ("q=0", "q=0.0", "q=0.00", "q=0.000") for p in params)
    return False


@cache
def _fallback_webp() -> bytes:
    img = Image.new("RGB", (600, 600), (241, 243, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle((225, 240, 375, 360), outline=(200, 204, 209), width=6)
    draw.ellipse((255, 265, 285, 295), fill=(200, 204, 209))
    draw.polygon([(235, 350), (290, 300), (320, 330), (345, 305), (365, 350)], fill=(200, 204, 209))
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=80)
    return buf.getvalue()


def _fallback() -> Response:
    return Response(
        _fallback_webp(), media_type="image/webp", headers={"Cache-Control": "public, max-age=300", **VARY}
    )


async def _enqueue_once(image_id: uuid.UUID, variant: str, formats: list[str]) -> None:
    """Avoid flooding the queue when many visitors hit the same uncached image."""
    try:
        key = f"images:queued:{image_id}:{variant}:{'+'.join(formats)}"
        if not await get_redis().set(key, "1", nx=True, ex=120):
            return
    except Exception:  # noqa: S110 - Redis down: still try to enqueue
        pass
    celery_app.send_task(
        PROCESS_TASK, args=[str(image_id)], kwargs={"variants": [variant], "formats": formats}
    )


@router.get("/{image_id}/metadata", response_model=ImageMetadataOut)
async def image_metadata(image_id: uuid.UUID, session: SessionDep) -> ImageMetadataOut:
    img = await session.get(ProductImage, image_id)
    if not img or not img.is_active:
        raise NotFoundError("Image not found")
    return ImageMetadataOut(
        id=img.id,
        product_id=img.product_id,
        width=img.original_width,
        height=img.original_height,
        format=img.original_format,
        quality_status=img.quality_status,
        variants={n: {**dims, "url": media_url(img.id, n)} for n, dims in img.available_variants.items()},
    )


@router.get("/{image_id}/{variant}", response_class=Response)
async def serve_image(image_id: uuid.UUID, variant: str, request: Request, session: SessionDep) -> Response:
    settings = await load_image_settings(session)
    if variant not in settings.profiles:
        raise NotFoundError("Unknown image variant")
    img = await session.get(ProductImage, image_id)
    if not img or not img.is_active:
        raise NotFoundError("Image not found")
    if img.quality_status in UNUSABLE:
        return _fallback()

    chosen = (
        pick_variant(variant, img.available_variants, settings.profiles)
        if img.available_variants
        else variant
    )
    storage = get_storage()
    want_avif = settings.avif_enabled and accepts_avif(request.headers.get("accept"))
    if img.content_hash and chosen:
        cache = ImageCache(session, storage, settings)
        entry: ImageCacheEntry | None = None
        fmt = "webp"
        if want_avif:
            entry, fmt = await cache.lookup(img.content_hash, chosen, "avif"), "avif"
        if entry is None:
            entry, fmt = await cache.lookup(img.content_hash, chosen), "webp"
            if entry is not None and want_avif:
                await _enqueue_once(img.id, chosen, ["avif"])  # serve WebP now, AVIF next time
        if entry is not None:
            await record_hit(True)
            await touch_image_access(session, img.id)
            etag = f'"{entry.key}"'
            headers = {"Cache-Control": HIT_CACHE_CONTROL, "ETag": etag, **VARY}
            if request.headers.get("if-none-match") == etag:
                return Response(status_code=304, headers=headers)
            path = storage.local_path(entry.key)
            if path is not None:
                return FileResponse(path, media_type=MEDIA_TYPES[fmt], headers=headers)
            data = await storage.get(entry.key)
            if data is not None:
                return Response(data, media_type=MEDIA_TYPES[fmt], headers=headers)

    await record_hit(False)
    await _enqueue_once(img.id, chosen or variant, ["webp", "avif"] if want_avif else ["webp"])
    # Any other ready copy (closest size first) beats a full-size original from the vendor's
    # server. Short cache so the right size is picked up once it exists.
    if img.content_hash:
        box = settings.profiles.get(chosen or variant, 0)
        others = sorted(
            (n for n in settings.profiles if n != (chosen or variant)),
            key=lambda n: abs(settings.profiles[n] - box),
        )
        cache = ImageCache(session, storage, settings)
        for other in others:
            for fmt in ["avif", "webp"] if want_avif else ["webp"]:
                entry = await cache.lookup(img.content_hash, other, fmt)
                path = storage.local_path(entry.key) if entry else None
                if entry is not None and path is not None:
                    return FileResponse(
                        path,
                        media_type=MEDIA_TYPES[fmt],
                        headers={"Cache-Control": "public, max-age=300", **VARY},
                    )
    if img.quality_status != QualityStatus.INACCESSIBLE and img.provider_image_url:
        # Original from the provider while we build the optimized copy. Not cached by browsers.
        return RedirectResponse(
            img.upgraded_url or img.provider_image_url,
            status_code=302,
            headers={"Cache-Control": "no-store", **VARY},
        )
    return _fallback()
