"""Image pipeline orchestration (SRS 8.6).

    product offers' image URLs -> product_images rows (sync_product_images)
    -> process(): check cache -> download (secure) -> validate + inspect -> render WebP variants
       -> store in cache -> save metadata

Heavy Pillow work runs in a thread so the event loop stays responsive.
"""

import asyncio
import uuid
from collections.abc import Iterable, Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.modules.catalog.models import Product, ProductOffer, ProductVariant
from app.modules.images.cache import ImageCache
from app.modules.images.fetcher import FetchError, TooLargeError, fetch_image
from app.modules.images.models import ProcessingStatus, ProductImage, QualityStatus
from app.modules.images.processing import InvalidImageError, hamming, inspect, render_variant
from app.modules.images.processing import supported_variants as compute_supported
from app.modules.images.settings import ImageSettings
from app.modules.images.storage.base import ImageStorage
from app.modules.providers.models import Provider

log = get_logger(__name__)

NEAR_DUPLICATE_BITS = 4  # dHash hamming distance treated as "same picture"
UNUSABLE = (QualityStatus.INVALID, QualityStatus.INACCESSIBLE, QualityStatus.PROCESSING_FAILED)


class ImagePipeline:
    def __init__(
        self, session: AsyncSession, storage: ImageStorage, settings: ImageSettings, transport: object = None
    ) -> None:
        self.s = session
        self.storage = storage
        self.settings = settings
        self.cache = ImageCache(session, storage, settings)
        self.transport = transport  # test hook for httpx

    async def process(
        self,
        image_id: uuid.UUID,
        variants: Sequence[str] | None = None,
        *,
        revalidate: bool = False,
        force: bool = False,
    ) -> ProductImage | None:
        img = await self.s.get(ProductImage, image_id)
        if img is None:
            return None
        wanted = [v for v in (variants or self.settings.eager_variants) if v in self.settings.profiles]

        # Already have everything? Then don't download or process again (SRS 8.6).
        if (
            not force
            and not revalidate
            and img.content_hash
            and img.processing_status == ProcessingStatus.DONE
        ):
            todo = [v for v in wanted if v in img.available_variants]
            if all([await self.cache.lookup(img.content_hash, v) for v in todo]):
                return img

        provider = await self.s.get(Provider, img.provider_id) if img.provider_id else None
        domains = provider.allowed_image_domains if provider else []
        img.processing_status = ProcessingStatus.PROCESSING
        await self.s.flush()
        try:
            fetched = await fetch_image(
                img.provider_image_url,
                allowed_domains=domains,
                max_bytes=self.settings.max_input_bytes,
                etag=img.source_etag if revalidate else None,
                last_modified=img.source_last_modified if revalidate else None,
                transport=self.transport,  # type: ignore[arg-type]
            )
            img.last_checked_at = func.now()
            if fetched.not_modified:
                img.processing_status = ProcessingStatus.DONE
                return img
            assert fetched.data is not None
            info, decoded = await asyncio.to_thread(inspect, fetched.data, self.settings)
        except FetchError as exc:
            return await self._fail(img, QualityStatus.INACCESSIBLE, str(exc), ProcessingStatus.FAILED)
        except (InvalidImageError, TooLargeError) as exc:
            return await self._fail(img, QualityStatus.INVALID, str(exc), ProcessingStatus.DONE)
        except Exception as exc:
            log.exception("image_processing_failed", image_id=str(image_id))
            return await self._fail(img, QualityStatus.PROCESSING_FAILED, repr(exc), ProcessingStatus.FAILED)

        old_hash = img.content_hash
        img.source_etag, img.source_last_modified = fetched.etag, fetched.last_modified
        img.original_width, img.original_height = info.width, info.height
        img.original_format, img.original_file_size = info.format, info.file_size
        img.content_hash, img.perceptual_hash = info.content_hash, info.perceptual_hash
        img.sharpness, img.has_alpha = info.sharpness, info.has_alpha
        img.quality_status = info.quality_status
        img.error_message = "; ".join(info.quality_notes) or None
        img.available_variants = (
            {}
            if info.quality_status == QualityStatus.INVALID
            else compute_supported(info.width, info.height, self.settings.profiles)
        )

        for name in [v for v in wanted if v in img.available_variants]:
            if await self.cache.lookup(info.content_hash, name):
                continue  # identical content already cached (e.g. same photo on another product)
            rendered = await asyncio.to_thread(
                render_variant,
                decoded,
                name,
                self.settings.profiles[name],
                self.settings.webp_quality,
                info.has_alpha,
            )
            await self.cache.store(info.content_hash, rendered)

        img.processing_status = ProcessingStatus.DONE
        await self.s.flush()
        if old_hash and old_hash != info.content_hash:
            await self.cache.invalidate_content(old_hash)  # source changed -> drop stale variants
        await self._mark_near_duplicate(img)
        return img

    async def _fail(
        self, img: ProductImage, quality: QualityStatus, message: str, processing: ProcessingStatus
    ) -> ProductImage:
        img.quality_status = quality
        img.processing_status = processing
        img.error_message = message[:2000]
        log.info("image_unusable", image_id=str(img.id), status=quality.value, reason=message[:200])
        await self.s.flush()
        return img

    async def _mark_near_duplicate(self, img: ProductImage) -> None:
        if not img.perceptual_hash:
            return
        siblings = await self.s.scalars(
            select(ProductImage).where(
                ProductImage.product_id == img.product_id,
                ProductImage.id != img.id,
                ProductImage.is_active.is_(True),
                ProductImage.duplicate_of_id.is_(None),
                ProductImage.perceptual_hash.is_not(None),
                ProductImage.sort_order < img.sort_order,  # keep the earlier one
            )
        )
        img.duplicate_of_id = None
        for other in siblings:
            assert other.perceptual_hash
            if hamming(other.perceptual_hash, img.perceptual_hash) <= NEAR_DUPLICATE_BITS:
                img.duplicate_of_id = other.id
                break


async def sync_product_images(session: AsyncSession, product_ids: Iterable[uuid.UUID]) -> list[uuid.UUID]:
    """Mirror image URLs from active offers into product_images. Returns ids needing processing.

    Existing rows keep their order/primary flag (admin-controlled); new URLs are appended.
    URLs no longer offered are deactivated, not deleted (history + cheap reactivation).
    """
    to_process: list[uuid.UUID] = []
    for pid in set(product_ids):
        product = await session.get(Product, pid)
        if product is None:
            continue
        rows = await session.execute(
            select(ProductOffer.provider_id, ProductOffer.image_urls)
            .join(ProductVariant, ProductVariant.id == ProductOffer.variant_id)
            .where(ProductVariant.product_id == pid, ProductOffer.is_active.is_(True))
            .order_by((ProductOffer.provider_id != product.content_provider_id), ProductOffer.created_at)
        )
        wanted: dict[str, uuid.UUID] = {}
        for provider_id, urls in rows:
            for url in urls or []:
                wanted.setdefault(url, provider_id)

        existing = {
            i.provider_image_url: i
            for i in await session.scalars(select(ProductImage).where(ProductImage.product_id == pid))
        }
        next_order = max((i.sort_order for i in existing.values()), default=-1) + 1
        for url, provider_id in wanted.items():
            img = existing.get(url)
            if img is None:
                img = ProductImage(
                    id=uuid.uuid4(),
                    product_id=pid,
                    provider_id=provider_id,
                    provider_image_url=url,
                    sort_order=next_order,
                    available_variants={},
                )
                next_order += 1
                session.add(img)
                to_process.append(img.id)
            elif not img.is_active:
                img.is_active = True
                to_process.append(img.id)
            elif img.processing_status == ProcessingStatus.PENDING:
                to_process.append(img.id)
        for url, img in existing.items():
            if url not in wanted and img.is_active:
                img.is_active = False
    await session.flush()
    return to_process


async def product_galleries(
    session: AsyncSession, product_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[ProductImage]]:
    """Customer-visible images per product: active, not near-duplicates, not broken. Primary first."""
    out: dict[uuid.UUID, list[ProductImage]] = {pid: [] for pid in product_ids}
    if not product_ids:
        return out
    rows = await session.scalars(
        select(ProductImage)
        .where(
            ProductImage.product_id.in_(product_ids),
            ProductImage.is_active.is_(True),
            ProductImage.duplicate_of_id.is_(None),
            ProductImage.quality_status.not_in(UNUSABLE),
        )
        .order_by(ProductImage.product_id, ProductImage.is_primary.desc(), ProductImage.sort_order)
    )
    for img in rows:
        out[img.product_id].append(img)
    return out


def pick_variant(
    requested: str, available: dict[str, dict[str, int]], profiles: dict[str, int]
) -> str | None:
    """The requested variant, or the largest available one smaller than it (never upscale)."""
    if requested in available:
        return requested
    box = profiles.get(requested, 0)
    smaller = [(profiles[n], n) for n in available if n in profiles and profiles[n] <= box]
    if smaller:
        return max(smaller)[1]
    return min(((profiles[n], n) for n in available if n in profiles), default=(0, None))[1]
