"""Temporary optimized-image cache (SRS 8.5).

Cache key = sha256(source content hash, variant, box size, quality, format, version). So:
  - identical source images share files (no duplicates),
  - a changed source image (new content hash) or new settings (quality/profile) => new key,
    and old entries simply age out,
  - clearing the cache is always safe: everything regenerates from the provider URL.

Eviction: entries past `expires_at` (sliding TTL, refreshed on access) are removed first,
then least-recently-used entries until usage is under 90% of the limit.

Shelf copies (the eager variants of images on live products) never expire by age: on a quiet
store most images go unviewed for a week, and an expired copy means the next shopper gets the
vendor's full-size original. They can still go under size pressure, after everything else.
"""

import hashlib
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.redis import get_redis
from app.modules.images.models import ImageCacheEntry
from app.modules.images.processing import RenderedVariant
from app.modules.images.settings import ImageSettings
from app.modules.images.storage.base import ImageStorage

log = get_logger(__name__)

CACHE_FORMAT_VERSION = "webp-v1"
TOUCH_INTERVAL = timedelta(minutes=10)  # throttle last-access writes
HITS_KEY, MISSES_KEY = "images:cache:hits", "images:cache:misses"
EVICT_TARGET_RATIO = 0.9


def cache_key(content_hash: str, variant: str, s: ImageSettings, fmt: str = "webp") -> str:
    box = s.profiles[variant]
    if fmt == "webp":  # unchanged key for WebP so existing cache files stay valid
        raw = f"{content_hash}:{variant}:{box}:{s.webp_quality}:{CACHE_FORMAT_VERSION}"
    else:
        raw = f"{content_hash}:{variant}:{box}:{s.avif_quality}:{fmt}-v1"
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(slots=True)
class CleanupResult:
    expired_removed: int = 0
    lru_removed: int = 0
    bytes_freed: int = 0
    orphans_removed: int = 0


class ImageCache:
    def __init__(self, session: AsyncSession, storage: ImageStorage, settings: ImageSettings) -> None:
        self.s = session
        self.storage = storage
        self.settings = settings

    async def lookup(self, content_hash: str, variant: str, fmt: str = "webp") -> ImageCacheEntry | None:
        """Entry whose file exists; refreshes LRU/TTL timestamps (throttled).

        Past its expiry but still on disk counts as a hit: cleanup decides what goes (shelf copies
        stay), and serving a file we still have beats redirecting to the vendor's original."""
        entry = await self.s.get(ImageCacheEntry, cache_key(content_hash, variant, self.settings, fmt))
        if entry is None:
            return None
        now = await self._now()
        if not await self.storage.exists(entry.key):
            return None
        if now - entry.last_accessed_at > TOUCH_INTERVAL:
            entry.last_accessed_at = now
            entry.expires_at = now + timedelta(days=self.settings.cache_ttl_days)
        return entry

    async def store(self, content_hash: str, rendered: RenderedVariant) -> ImageCacheEntry:
        key = cache_key(content_hash, rendered.name, self.settings, rendered.fmt)
        await self.storage.put(key, rendered.data)
        now = await self._now()
        values = {
            "key": key,
            "content_hash": content_hash,
            "variant": rendered.name,
            "width": rendered.width,
            "height": rendered.height,
            "size_bytes": len(rendered.data),
            "created_at": now,
            "last_accessed_at": now,
            "expires_at": now + timedelta(days=self.settings.cache_ttl_days),
        }
        stmt = insert(ImageCacheEntry).values(**values)
        await self.s.execute(
            stmt.on_conflict_do_update(
                index_elements=["key"], set_={k: v for k, v in values.items() if k != "key"}
            )
        )
        entry = await self.s.get(ImageCacheEntry, key, populate_existing=True)
        assert entry is not None
        return entry

    async def invalidate_content(self, content_hash: str, *, unless_used: bool = True) -> int:
        """Drop all variants of a source version (when the provider image changed)."""
        if unless_used:
            from app.modules.images.models import ProductImage

            still_used = await self.s.scalar(
                select(func.count()).where(ProductImage.content_hash == content_hash)
            )
            if still_used:
                return 0
        keys = list(
            await self.s.scalars(
                select(ImageCacheEntry.key).where(ImageCacheEntry.content_hash == content_hash)
            )
        )
        await self._remove(keys)
        return len(keys)

    async def usage_bytes(self) -> int:
        return int(await self.s.scalar(select(func.coalesce(func.sum(ImageCacheEntry.size_bytes), 0))) or 0)

    async def cleanup(self, *, clear_all: bool = False) -> CleanupResult:
        result = CleanupResult()
        if clear_all:
            rows = (await self.s.execute(select(ImageCacheEntry.key, ImageCacheEntry.size_bytes))).all()
            await self.s.execute(delete(ImageCacheEntry))
            await self.storage.clear()
            result.expired_removed = len(rows)
            result.bytes_freed = sum(r.size_bytes for r in rows)
            return result

        now = await self._now()
        shelf = self._shelf_entry()
        expired = (
            await self.s.execute(
                select(ImageCacheEntry.key, ImageCacheEntry.size_bytes).where(
                    ImageCacheEntry.expires_at <= now, ~shelf
                )
            )
        ).all()
        await self._remove([r.key for r in expired])
        result.expired_removed = len(expired)
        result.bytes_freed += sum(r.size_bytes for r in expired)

        usage, limit = await self.usage_bytes(), self.settings.cache_max_bytes
        if usage > limit:
            target = int(limit * EVICT_TARGET_RATIO)
            stream = await self.s.stream(
                select(ImageCacheEntry.key, ImageCacheEntry.size_bytes).order_by(
                    shelf.asc(),
                    ImageCacheEntry.last_accessed_at,  # shelf copies go last
                )
            )
            victims: list[str] = []
            async for r in stream:
                if usage <= target:
                    break
                victims.append(r.key)
                usage -= r.size_bytes
                result.bytes_freed += r.size_bytes
            await stream.close()
            await self._remove(victims)
            result.lru_removed = len(victims)
        log.info("image_cache_cleanup", **asdict(result))
        return result

    def _shelf_entry(self) -> Any:
        """SQL condition: this entry is an eager variant of an active image on a live product."""
        from app.modules.catalog.models import Product, ProductStatus
        from app.modules.images.models import ProductImage

        live_hashes = (
            select(ProductImage.content_hash)
            .join(Product, Product.id == ProductImage.product_id)
            .where(
                ProductImage.is_active.is_(True),
                ProductImage.content_hash.is_not(None),
                Product.status == ProductStatus.ACTIVE,
            )
        )
        return and_(
            ImageCacheEntry.variant.in_(self.settings.eager_variants),
            ImageCacheEntry.content_hash.in_(live_hashes),
        )

    async def missing_shelf_keys(self, keys: list[str]) -> set[str]:
        """Which of these cache keys have no entry yet."""
        if not keys:
            return set()
        have = set(await self.s.scalars(select(ImageCacheEntry.key).where(ImageCacheEntry.key.in_(keys))))
        return set(keys) - have

    async def stats(self) -> dict[str, int | float]:
        row = (
            await self.s.execute(
                select(
                    func.count(ImageCacheEntry.key), func.coalesce(func.sum(ImageCacheEntry.size_bytes), 0)
                )
            )
        ).one()
        hits = misses = 0
        try:
            r = get_redis()
            hits, misses = (int(v or 0) for v in await r.mget(HITS_KEY, MISSES_KEY))
        except Exception:
            log.warning("image_cache_stats_redis_unavailable")
        total = hits + misses
        return {
            "entries": int(row[0]),
            "usage_bytes": int(row[1]),
            "limit_bytes": self.settings.cache_max_bytes,
            "usage_ratio": round(int(row[1]) / self.settings.cache_max_bytes, 4),
            "hits": hits,
            "misses": misses,
            "hit_ratio": round(hits / total, 4) if total else 0.0,
        }

    async def _remove(self, keys: list[str]) -> None:
        for i in range(0, len(keys), 500):
            chunk = keys[i : i + 500]
            await self.s.execute(delete(ImageCacheEntry).where(ImageCacheEntry.key.in_(chunk)))
            for k in chunk:
                await self.storage.delete(k)

    async def _now(self) -> datetime:
        now: datetime | None = await self.s.scalar(select(func.now()))
        assert now is not None
        return now


async def record_hit(hit: bool) -> None:
    try:
        await get_redis().incr(HITS_KEY if hit else MISSES_KEY)
    except Exception:  # metrics are best-effort; never fail image delivery
        log.debug("image_cache_metric_failed")


async def touch_image_access(session: AsyncSession, image_id: object) -> None:
    from app.modules.images.models import ProductImage

    await session.execute(
        update(ProductImage)
        .where(ProductImage.id == image_id)
        .where(
            (ProductImage.last_accessed_at.is_(None))
            | (ProductImage.last_accessed_at < func.now() - TOUCH_INTERVAL)
        )
        .values(last_accessed_at=func.now())
    )
