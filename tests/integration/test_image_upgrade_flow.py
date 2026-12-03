"""Better images (SRS 8.4): upgrade low-res images, fall back if the upgrade disappears, keep the
best copy among duplicates, quality-first gallery."""

import io
import re
import uuid
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from sqlalchemy import select

from app.modules.images import fetcher
from app.modules.images.models import ProductImage, QualityStatus
from app.modules.images.service import ImagePipeline, product_galleries, sync_product_images
from app.modules.images.settings import ImageSettingsUpdate, load_image_settings, update_image_settings
from app.modules.images.storage.local_fs import LocalFSStorage
from tests.images_helpers import noise_image
from tests.integration.test_images import _product_with_images


@cache
def _photo(seed: str) -> Any:
    # Blocky "photo": keeps its structure when resized (like real product shots; pure noise doesn't),
    # so different sizes of the same photo are recognised as the same picture.
    return noise_image(16, 16, seed=sum(seed.encode())).resize((1600, 1600), Image.Resampling.NEAREST)


class SizedCDN:
    """picsum-like: /seed/<name>/<w>/<h> serves the same photo resized (like real shop CDNs)."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.max_size = 1600  # biggest size that exists at the source
        self.broken_sizes: set[int] = set()

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req.url.path)
        m = re.match(r"^/seed/([^/]+)/(\d+)/(\d+)$", req.url.path)
        if not m:
            return httpx.Response(404)
        w = min(int(m.group(2)), self.max_size)
        if w in self.broken_sizes:
            return httpx.Response(404)
        buf = io.BytesIO()
        _photo(m.group(1)).resize((w, w)).save(buf, format="JPEG", quality=90)
        return httpx.Response(200, content=buf.getvalue(), headers={"content-type": "image/jpeg"})


@pytest.fixture
async def low_res_threshold(sessionmaker: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    async def _public(host: str, port: int) -> None:
        return None

    monkeypatch.setattr(fetcher, "_check_public_ip", _public)
    async with sessionmaker() as s:  # 800px images count as low resolution for these tests
        await update_image_settings(s, ImageSettingsUpdate(min_dimension_px=1000))
        await s.commit()
    yield
    async with sessionmaker() as s:
        await update_image_settings(s, ImageSettingsUpdate(min_dimension_px=300))
        await s.commit()


async def _process(
    sm: Any, storage: LocalFSStorage, cdn: SizedCDN, image_id: uuid.UUID, **kw: Any
) -> ProductImage:
    async with sm() as s:
        pipe = ImagePipeline(s, storage, await load_image_settings(s), httpx.MockTransport(cdn))
        img = await pipe.process(image_id, **kw)
        await s.commit()
        assert img is not None
        await s.refresh(img)  # load DB-generated values (timestamps) before the session closes
        return img


async def _first_image(sm: Any, product_id: uuid.UUID) -> uuid.UUID:
    async with sm() as s:
        return await s.scalar(select(ProductImage.id).where(ProductImage.product_id == product_id))  # type: ignore[return-value]


async def test_low_res_image_is_upgraded_then_falls_back(
    sessionmaker: Any, tmp_path: Path, low_res_threshold: None
) -> None:
    storage, cdn = LocalFSStorage(tmp_path), SizedCDN()
    pid = await _product_with_images(sessionmaker, 990_001)
    image_id = await _first_image(sessionmaker, pid)

    img = await _process(sessionmaker, storage, cdn, image_id)
    assert img.upgraded_url and img.upgraded_url.endswith("/1600/1600")
    assert (img.original_width, img.quality_status) == (1600, QualityStatus.APPROVED)
    assert "zoom" in img.available_variants  # only possible with the larger source
    assert [c.rsplit("/", 2)[-2] for c in cdn.calls] == ["800", "1600"]

    # The larger copy disappears later: fall back to the original, don't retry upgrades every run.
    cdn.broken_sizes = {1600}
    cdn.calls.clear()
    img = await _process(sessionmaker, storage, cdn, image_id, force=True)
    assert img.upgraded_url is None and img.original_width == 800
    assert img.quality_status == QualityStatus.LOW_RESOLUTION
    assert [c.rsplit("/", 2)[-2] for c in cdn.calls] == ["1600", "800"]  # no new candidate attempts


async def test_no_better_version_is_remembered(
    sessionmaker: Any, tmp_path: Path, low_res_threshold: None
) -> None:
    storage, cdn = LocalFSStorage(tmp_path), SizedCDN()
    cdn.max_size = 800  # source has nothing bigger
    pid = await _product_with_images(sessionmaker, 990_002)
    image_id = await _first_image(sessionmaker, pid)

    img = await _process(sessionmaker, storage, cdn, image_id)
    assert img.quality_status == QualityStatus.LOW_RESOLUTION and img.upgraded_url is None
    assert img.upgrade_checked_at is not None and len(cdn.calls) == 2  # original + one candidate

    cdn.calls.clear()
    await _process(sessionmaker, storage, cdn, image_id, force=True)
    assert len(cdn.calls) == 1  # checked recently: candidates aren't tried again for a week


async def test_duplicates_keep_the_best_copy_and_gallery_prefers_quality(
    sessionmaker: Any, tmp_path: Path, low_res_threshold: None
) -> None:
    storage, cdn = LocalFSStorage(tmp_path), SizedCDN()
    pid = await _product_with_images(sessionmaker, 990_003)
    async with sessionmaker() as s:
        original = await s.scalar(select(ProductImage).where(ProductImage.product_id == pid))
        # Same photo from another vendor: a small copy listed FIRST, a big copy listed later.
        common = {"product_id": pid, "provider_id": original.provider_id, "available_variants": {}}
        small = ProductImage(
            id=uuid.uuid4(),
            provider_image_url="https://picsum.photos/seed/dup/300/300",
            sort_order=-1,
            upgrade_checked_at=datetime.now(UTC),  # no upgrade: stay small
            **common,
        )
        big = ProductImage(
            id=uuid.uuid4(),
            provider_image_url="https://picsum.photos/seed/dup/1600/1600",
            sort_order=5,
            **common,
        )
        s.add_all([small, big])
        await s.commit()
        small_id, big_id = small.id, big.id

    await _process(sessionmaker, storage, cdn, small_id)
    await _process(sessionmaker, storage, cdn, big_id)
    async with sessionmaker() as s:
        small_row = await s.get(ProductImage, small_id)
        big_row = await s.get(ProductImage, big_id)
        assert small_row.duplicate_of_id == big_id and big_row.duplicate_of_id is None
        gallery = (await product_galleries(s, [pid]))[pid]
    assert small_id not in {g.id for g in gallery}
    assert gallery[0].quality_status == QualityStatus.APPROVED  # good images first


async def test_sync_keeps_upgraded_rows(sessionmaker: Any, tmp_path: Path, low_res_threshold: None) -> None:
    """Re-syncing offers must not treat an upgraded image as a new/removed URL."""
    storage, cdn = LocalFSStorage(tmp_path), SizedCDN()
    pid = await _product_with_images(sessionmaker, 990_004)
    image_id = await _first_image(sessionmaker, pid)
    await _process(sessionmaker, storage, cdn, image_id)
    async with sessionmaker() as s:
        assert await sync_product_images(s, [pid]) == []
        await s.commit()
        row = await s.get(ProductImage, image_id)
    assert row.is_active and row.upgraded_url
