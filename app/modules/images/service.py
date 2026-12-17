"""Image pipeline orchestration (SRS 8.6).

    product offers' image URLs -> product_images rows (sync_product_images)
    -> process(): check cache -> download (secure) -> validate + inspect -> render WebP variants
       -> store in cache -> save metadata

Heavy Pillow work runs in a thread so the event loop stays responsive.
"""

import asyncio
import hashlib
import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta

from PIL import Image
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.modules.catalog.models import Product, ProductOffer, ProductVariant
from app.modules.images import enhance
from app.modules.images.cache import ImageCache
from app.modules.images.fetcher import FetchError, FetchResult, TooLargeError, fetch_image
from app.modules.images.models import ProcessingStatus, ProductImage, QualityStatus
from app.modules.images.processing import Inspection, InvalidImageError, hamming, inspect, render_variant
from app.modules.images.processing import supported_variants as compute_supported
from app.modules.images.settings import ImageSettings
from app.modules.images.storage.base import ImageStorage
from app.modules.images.upgrade import upgrade_candidates
from app.modules.providers.adapters.registry import get_adapter_class
from app.modules.providers.models import Provider

log = get_logger(__name__)

NEAR_DUPLICATE_BITS = 4  # dHash hamming distance treated as "same picture"
UPGRADEABLE = (QualityStatus.LOW_RESOLUTION, QualityStatus.BLURRY)
UPGRADE_MIN_GAIN = 1.5  # a replacement must have at least 1.5x the pixels
UPGRADE_RECHECK = timedelta(days=7)
_QUALITY_RANK = {QualityStatus.APPROVED: 0, QualityStatus.LOW_RESOLUTION: 1, QualityStatus.BLURRY: 1}


def _rank(info: Inspection) -> tuple[int, int]:
    return (_QUALITY_RANK.get(info.quality_status, 2), -(info.width * info.height))


def _keep_order(img: ProductImage) -> tuple[int, int, int]:
    area = (img.original_width or 0) * (img.original_height or 0)
    return (_QUALITY_RANK.get(img.quality_status, 2), -area, img.sort_order)


def _upgrade_due(img: ProductImage) -> bool:
    checked = img.upgrade_checked_at
    return checked is None or datetime.now(UTC) - checked > UPGRADE_RECHECK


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
        formats: Sequence[str] = ("webp",),
    ) -> ProductImage | None:
        img = await self.s.get(ProductImage, image_id)
        if img is None:
            return None
        wanted = [v for v in (variants or self.settings.eager_variants) if v in self.settings.profiles]
        fmts = [f for f in formats if f == "webp" or (f == "avif" and self.settings.avif_enabled)] or ["webp"]

        # Already have everything? Then don't download or process again (SRS 8.6).
        if (
            not force
            and not revalidate
            and img.content_hash
            and img.processing_status == ProcessingStatus.DONE
        ):
            todo = [v for v in wanted if v in img.available_variants]
            if all([await self.cache.lookup(img.content_hash, v, f) for v in todo for f in fmts]):
                return img

        provider = await self.s.get(Provider, img.provider_id) if img.provider_id else None
        domains = provider.allowed_image_domains if provider else []
        img.processing_status = ProcessingStatus.PROCESSING
        await self.s.flush()
        try:
            try:
                fetched = await self._fetch(
                    img.upgraded_url or img.provider_image_url, domains, img if revalidate else None
                )
            except FetchError:
                if not img.upgraded_url:
                    raise
                # The larger copy went away: fall back to the provider's original URL.
                img.upgraded_url = None
                fetched = await self._fetch(img.provider_image_url, domains, None)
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

        if info.quality_status in UPGRADEABLE and img.upgraded_url is None and _upgrade_due(img):
            img.upgrade_checked_at = func.now()
            better = await self._find_upgrade(img, provider, domains, info.width * info.height)
            if better is not None:
                img.upgraded_url, fetched, info, decoded = better
                log.info("image_upgraded", image_id=str(img.id), url=img.upgraded_url[:200])

        info, decoded = await self._enhance(img, info, decoded)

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

        for name, fmt in [(v, f) for v in wanted if v in img.available_variants for f in fmts]:
            if await self.cache.lookup(info.content_hash, name, fmt):
                continue  # identical content already cached (e.g. same photo on another product)
            rendered = await asyncio.to_thread(
                render_variant,
                decoded,
                name,
                self.settings.profiles[name],
                self.settings.avif_quality if fmt == "avif" else self.settings.webp_quality,
                info.has_alpha,
                fmt,
            )
            await self.cache.store(info.content_hash, rendered)

        img.processing_status = ProcessingStatus.DONE
        await self.s.flush()
        if old_hash and old_hash != info.content_hash:
            await self.cache.invalidate_content(old_hash)  # source changed -> drop stale variants
        await self._mark_near_duplicate(img)
        return img

    async def _enhance(
        self, img: ProductImage, info: Inspection, decoded: Image.Image
    ) -> tuple[Inspection, Image.Image]:
        """Last resort for a still-too-small photo: upscale it 2x (see enhance.py).

        The cache key follows the content hash, so the enhanced copy gets its own hash: variants made
        from the tiny original are dropped and nothing stale is served."""
        floor = self.settings.min_dimension_px
        if (
            info.quality_status != QualityStatus.LOW_RESOLUTION
            or not self.settings.enhance_enabled
            or not enhance.available()
            or not enhance.can_reach(info.width, info.height, floor)
        ):
            return info, decoded
        bigger = await asyncio.to_thread(enhance.enhance_2x, decoded)
        if bigger is None:
            return info, decoded
        note = f"enhanced 2x from {info.width}x{info.height}"
        info.content_hash = hashlib.sha256(f"{info.content_hash}:edsr-x2".encode()).hexdigest()
        info.width, info.height = bigger.size
        info.quality_status = QualityStatus.APPROVED
        info.quality_notes = [note]
        log.info("image_enhanced", image_id=str(img.id), size=f"{info.width}x{info.height}")
        return info, bigger

    async def _fetch(self, url: str, domains: list[str], conditional: ProductImage | None) -> FetchResult:
        return await fetch_image(
            url,
            allowed_domains=domains,
            max_bytes=self.settings.max_input_bytes,
            etag=conditional.source_etag if conditional else None,
            last_modified=conditional.source_last_modified if conditional else None,
            transport=self.transport,  # type: ignore[arg-type]
        )

    async def _find_upgrade(
        self, img: ProductImage, provider: Provider | None, domains: list[str], current_area: int
    ) -> tuple[str, FetchResult, Inspection, Image.Image] | None:
        """Try larger versions of a low-res/blurry image; return the best genuinely better one."""
        provider_rules = (
            get_adapter_class(provider.adapter_key).image_upgrade_candidates(img.provider_image_url)
            if provider
            else []
        )
        best: tuple[str, FetchResult, Inspection, Image.Image] | None = None
        for url in upgrade_candidates(img.provider_image_url, provider_rules):
            try:
                fetched = await self._fetch(url, domains, None)
                assert fetched.data is not None
                info, decoded = await asyncio.to_thread(inspect, fetched.data, self.settings)
            except (FetchError, InvalidImageError, TooLargeError, AssertionError):
                continue  # candidate doesn't exist / isn't allowed / isn't an image
            area = info.width * info.height
            if info.quality_status == QualityStatus.INVALID or area < current_area * UPGRADE_MIN_GAIN:
                continue
            if best is None or _rank(info) < _rank(best[2]):
                best = (url, fetched, info, decoded)
        return best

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
        """Same picture more than once (e.g. two vendors' copies): show only the best copy -
        highest quality, then most pixels, then the admin's order - and hide the rest."""
        if not img.perceptual_hash:
            return
        siblings = await self.s.scalars(
            select(ProductImage).where(
                ProductImage.product_id == img.product_id,
                ProductImage.id != img.id,
                ProductImage.is_active.is_(True),
                ProductImage.perceptual_hash.is_not(None),
            )
        )
        group = [img] + [
            o
            for o in siblings
            if hamming(o.perceptual_hash or "0", img.perceptual_hash) <= NEAR_DUPLICATE_BITS
        ]
        keeper = min(group, key=_keep_order)
        for member in group:
            member.duplicate_of_id = None if member is keeper else keeper.id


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
        .order_by(
            ProductImage.product_id,
            ProductImage.is_primary.desc(),  # admin's choice always wins
            case(
                (ProductImage.quality_status == QualityStatus.APPROVED, 0),
                (ProductImage.quality_status.in_(UPGRADEABLE), 1),
                else_=2,
            ),
            ProductImage.sort_order,
        )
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
