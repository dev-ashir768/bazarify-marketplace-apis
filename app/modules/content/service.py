"""Home page banners: upload (validated + re-encoded), edit, schedule, and what the storefront shows."""

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import AppError, NotFoundError
from app.modules.content.models import Banner, BannerPlacement
from app.modules.content.schemas import (
    AdminBannerOut,
    BannerFields,
    BannerOut,
    BannerUpdate,
    StorefrontBanners,
)
from app.modules.images.processing import InvalidImageError, inspect, render_variant
from app.modules.images.settings import ImageSettings, env_defaults
from app.modules.images.storage.base import ImageStorage
from app.modules.images.storage.local_fs import LocalFSStorage

BANNER_BOX = 2400  # longest side; covers the full-width hero on 2x screens
BANNER_MIN_WIDTH = 600
BANNER_QUALITY = 85


@lru_cache
def get_banner_storage() -> ImageStorage:
    return LocalFSStorage(get_settings().banner_images_dir)


def banner_image_url(b: Banner) -> str:
    # Relative: the storefront and portal proxy /api/v1 themselves. ?v= busts caches on replace.
    return f"{get_settings().api_v1_prefix}/banners/images/{b.id}?v={b.storage_key[:12]}"


def is_live(b: Banner, now: datetime) -> bool:
    return (
        b.is_active and (b.starts_at is None or b.starts_at <= now) and (b.ends_at is None or b.ends_at > now)
    )


def to_public(b: Banner) -> BannerOut:
    return BannerOut(
        id=b.id, alt_text=b.alt_text, link_url=b.link_url, image_url=banner_image_url(b),
        width=b.width, height=b.height,
    )  # fmt: skip


def to_admin(b: Banner, now: datetime | None = None) -> AdminBannerOut:
    return AdminBannerOut.model_validate(
        {
            **{c: getattr(b, c) for c in AdminBannerOut.model_fields if hasattr(b, c)},
            "image_url": banner_image_url(b),
            "live": is_live(b, now or datetime.now(UTC)),
        }
    )


class BannerService:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session
        self.cfg = get_settings()

    async def _encode(self, data: bytes) -> tuple[str, int, int, int]:
        max_mb = self.cfg.banner_image_max_mb
        settings = ImageSettings.model_validate({**env_defaults(), "max_input_mb": max_mb})
        try:
            info, img = await asyncio.to_thread(inspect, data, settings)
        except InvalidImageError as exc:
            raise AppError(f"Invalid image: {exc}") from None
        if info.width < BANNER_MIN_WIDTH:
            raise AppError(f"Image is too small ({info.width}px wide); use at least {BANNER_MIN_WIDTH}px")
        # Re-encode: strips metadata (EXIF/GPS) and anything hidden in the uploaded file.
        out = await asyncio.to_thread(
            render_variant, img, "banner", BANNER_BOX, BANNER_QUALITY, info.has_alpha
        )
        key = hashlib.sha256(out.data).hexdigest()
        await get_banner_storage().put(key, out.data)
        return key, out.width, out.height, len(out.data)

    async def _drop_file_if_unused(self, key: str) -> None:
        if not await self.s.scalar(select(func.count()).where(Banner.storage_key == key)):
            await get_banner_storage().delete(key)

    async def get(self, banner_id: uuid.UUID) -> Banner:
        b = await self.s.get(Banner, banner_id)
        if b is None:
            raise NotFoundError("Banner not found")
        return b

    async def create(self, fields: BannerFields, data: bytes) -> Banner:
        key, w, h, size = await self._encode(data)
        b = Banner(
            id=uuid.uuid4(), **fields.model_dump(), storage_key=key, width=w, height=h, size_bytes=size
        )
        self.s.add(b)
        await self.s.flush()
        await self.s.refresh(b)
        return b

    async def update(self, banner_id: uuid.UUID, patch: BannerUpdate) -> Banner:
        b = await self.get(banner_id)
        changes: dict[str, Any] = patch.model_dump(exclude_unset=True)
        for k, v in changes.items():
            if k in ("title", "alt_text", "placement", "sort_order", "is_active") and v is None:
                continue  # required fields: null means "leave as is"
            setattr(b, k, v)
        if b.starts_at and b.ends_at and b.ends_at <= b.starts_at:
            raise AppError("End time must be after the start time")
        await self.s.flush()
        await self.s.refresh(b)
        return b

    async def replace_image(self, banner_id: uuid.UUID, data: bytes) -> Banner:
        b = await self.get(banner_id)
        old = b.storage_key
        b.storage_key, b.width, b.height, b.size_bytes = await self._encode(data)
        await self.s.flush()
        if old != b.storage_key:
            await self._drop_file_if_unused(old)
        await self.s.refresh(b)
        return b

    async def delete(self, banner_id: uuid.UUID) -> None:
        b = await self.get(banner_id)
        key = b.storage_key
        await self.s.delete(b)
        await self.s.flush()
        await self._drop_file_if_unused(key)

    async def list_all(self, placement: BannerPlacement | None = None) -> list[Banner]:
        q = select(Banner).order_by(Banner.placement, Banner.sort_order, Banner.created_at)
        if placement:
            q = q.where(Banner.placement == placement)
        return list(await self.s.scalars(q))

    async def storefront(self, now: datetime | None = None) -> StorefrontBanners:
        now = now or datetime.now(UTC)
        rows = await self.s.scalars(
            select(Banner)
            .where(
                Banner.is_active,
                or_(Banner.starts_at.is_(None), Banner.starts_at <= now),
                or_(Banner.ends_at.is_(None), Banner.ends_at > now),
            )
            .order_by(Banner.sort_order, Banner.created_at)
        )
        out: dict[str, list[BannerOut]] = {p.value: [] for p in BannerPlacement}
        for b in rows:
            out[b.placement.value].append(to_public(b))
        return StorefrontBanners(**out)
