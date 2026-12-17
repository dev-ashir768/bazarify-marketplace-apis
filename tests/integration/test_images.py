"""Phase 4: product images -> secure fetch -> WebP variants -> VPS cache -> delivery + admin."""

import io
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update

from app.modules.catalog.models import Product, ProductStatus
from app.modules.images import fetcher
from app.modules.images.cache import ImageCache
from app.modules.images.models import ImageCacheEntry, ProcessingStatus, ProductImage, QualityStatus
from app.modules.images.service import ImagePipeline, sync_product_images
from app.modules.images.settings import ImageSettingsUpdate, load_image_settings, update_image_settings
from app.modules.images.storage.local_fs import LocalFSStorage
from tests.images_helpers import jpeg
from tests.integration.test_catalog import _products_for, _sync_and_normalize

API = "/api/v1"


class FakeCDN:
    """Serves deterministic JPEGs for picsum.photos URLs; can be switched to fail or change."""

    def __init__(self) -> None:
        self.calls = 0
        self.mode = "ok"  # ok | changed | missing
        self.size = 800

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.mode == "missing":
            return httpx.Response(404)
        seed = sum(req.url.path.encode()) + (999 if self.mode == "changed" else 0)
        return httpx.Response(
            200, content=jpeg(self.size, self.size, seed), headers={"content-type": "image/jpeg"}
        )


@pytest.fixture
def env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sent_tasks: list[tuple[str, Any, Any]]
) -> dict[str, Any]:
    async def _public(host: str, port: int) -> None:
        return None

    monkeypatch.setattr(fetcher, "_check_public_ip", _public)  # no real DNS in tests
    storage = LocalFSStorage(tmp_path)
    for mod in ("app.api.v1.public.media", "app.api.v1.admin.images"):
        monkeypatch.setattr(f"{mod}.get_storage", lambda: storage)
    return {"storage": storage, "cdn": FakeCDN(), "sent": sent_tasks}


async def _product_with_images(sm: Any, seed: int, *, domains: list[str] | None = None) -> uuid.UUID:
    from app.modules.providers.repository import ProviderRepository
    from app.modules.providers.schemas import ProviderCreate
    from app.modules.providers.service import ProviderService

    async with sm() as s:
        svc = ProviderService(ProviderRepository(s))
        p = await svc.create(
            ProviderCreate(
                code=f"img_{uuid.uuid4().hex[:8]}",
                name="Img",
                adapter_key="mock",
                allowed_image_domains=["picsum.photos"] if domains is None else domains,
            )
        )
        await svc.set_credentials(p.id, {"product_count": 1, "catalog_seed": seed, "id_prefix": "I"})
        await s.commit()
    await _sync_and_normalize(sm, p.id)
    product = (await _products_for(sm, p.id))[0]
    async with sm() as s:
        await sync_product_images(s, [product.id])
        await s.commit()
    return product.id


async def _process(sm: Any, env: dict[str, Any], product_id: uuid.UUID, **kw: Any) -> ProductImage:
    async with sm() as s:
        img = await s.scalar(select(ProductImage).where(ProductImage.product_id == product_id))
        assert img is not None
        pipe = ImagePipeline(s, env["storage"], await load_image_settings(s), httpx.MockTransport(env["cdn"]))
        out = await pipe.process(img.id, **kw)
        await s.commit()
        assert out is not None
        return out


async def test_pipeline_generates_variants_and_reuses_cache(sessionmaker: Any, env: dict[str, Any]) -> None:
    pid = await _product_with_images(sessionmaker, 700_001)
    img = await _process(sessionmaker, env, pid)
    assert img.processing_status == ProcessingStatus.DONE
    assert img.quality_status == QualityStatus.APPROVED
    assert (img.original_width, img.original_height, img.original_format) == (800, 800, "JPEG")
    assert set(img.available_variants) == {"thumbnail", "small", "medium", "large"}  # 800px: no upscale
    assert env["cdn"].calls == 1

    async with sessionmaker() as s:
        entries = list(
            await s.scalars(select(ImageCacheEntry).where(ImageCacheEntry.content_hash == img.content_hash))
        )
    assert {e.variant for e in entries} == {"small", "medium"}  # eager variants only
    assert all(env["storage"].local_path(e.key).is_file() for e in entries)

    # Cached and valid -> no download, no processing.
    await _process(sessionmaker, env, pid)
    assert env["cdn"].calls == 1

    # On-demand variant renders just that one.
    await _process(sessionmaker, env, pid, variants=["large"])
    async with sessionmaker() as s:
        n = await s.scalar(select(func.count()).where(ImageCacheEntry.content_hash == img.content_hash))
    assert n == 3


async def test_source_change_invalidates_old_cache(sessionmaker: Any, env: dict[str, Any]) -> None:
    pid = await _product_with_images(sessionmaker, 700_002)
    first = await _process(sessionmaker, env, pid)
    env["cdn"].mode = "changed"
    second = await _process(sessionmaker, env, pid, force=True)
    assert second.content_hash != first.content_hash
    async with sessionmaker() as s:
        stale = await s.scalar(select(func.count()).where(ImageCacheEntry.content_hash == first.content_hash))
    assert stale == 0


async def test_inaccessible_and_blocked_images(
    sessionmaker: Any, env: dict[str, Any], client: AsyncClient
) -> None:
    pid = await _product_with_images(sessionmaker, 700_003)
    env["cdn"].mode = "missing"
    img = await _process(sessionmaker, env, pid)
    assert img.quality_status == QualityStatus.INACCESSIBLE and "404" in (img.error_message or "")
    # Broken image -> neutral fallback, never a redirect to a dead URL.
    r = await client.get(f"{API}/media/{img.id}/medium")
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"

    blocked_pid = await _product_with_images(sessionmaker, 700_004, domains=[])  # no approved domains
    env["cdn"].mode = "ok"
    calls = env["cdn"].calls
    blocked = await _process(sessionmaker, env, blocked_pid)
    assert blocked.quality_status == QualityStatus.INACCESSIBLE
    assert env["cdn"].calls == calls  # never contacted


async def test_media_delivery_hit_miss_and_etag(
    sessionmaker: Any, env: dict[str, Any], client: AsyncClient
) -> None:
    pid = await _product_with_images(sessionmaker, 700_005)
    img = await _process(sessionmaker, env, pid)

    hit = await client.get(f"{API}/media/{img.id}/medium")
    assert hit.status_code == 200 and hit.headers["content-type"] == "image/webp"
    assert "max-age" in hit.headers["cache-control"]
    assert str(env["storage"].root) not in hit.text  # no internal paths leak

    not_modified = await client.get(
        f"{API}/media/{img.id}/medium", headers={"If-None-Match": hit.headers["etag"]}
    )
    assert not_modified.status_code == 304

    # zoom > source: falls back to largest supported (large) -> not cached yet -> the closest ready
    # copy (medium) for a few minutes, never the vendor's full-size original; large is queued.
    near = await client.get(f"{API}/media/{img.id}/zoom", follow_redirects=False)
    assert near.status_code == 200 and near.headers["content-type"] == "image/webp"
    assert near.headers["cache-control"] == "public, max-age=300"
    assert any(
        n.endswith("process_image") and kw == {"variants": ["large"], "formats": ["webp"]}
        for n, _, kw in env["sent"]
    )
    # Nothing ready at all -> provider original while the copies are built.
    async with sessionmaker() as s:
        await s.execute(delete(ImageCacheEntry).where(ImageCacheEntry.content_hash == img.content_hash))
        await s.commit()
    miss = await client.get(f"{API}/media/{img.id}/zoom", follow_redirects=False)
    assert miss.status_code == 302 and miss.headers["location"].startswith("https://picsum.photos/")

    meta = (await client.get(f"{API}/media/{img.id}/metadata")).json()
    assert meta["width"] == 800 and "zoom" not in meta["variants"]

    assert (await client.get(f"{API}/media/{img.id}/../../etc")).status_code == 404
    assert (await client.get(f"{API}/media/{img.id}/original")).status_code == 404

    detail = (await client.get(f"{API}/products/{pid}")).json()
    assert detail["images"][0]["id"] == str(img.id)
    assert detail["image_url"].endswith(f"/media/{img.id}/medium")


async def test_cache_ttl_and_lru_cleanup(sessionmaker: Any, env: dict[str, Any]) -> None:
    pid1 = await _product_with_images(sessionmaker, 700_006)
    pid2 = await _product_with_images(sessionmaker, 700_007)
    img1 = await _process(sessionmaker, env, pid1)
    img2 = await _process(sessionmaker, env, pid2)

    async with sessionmaker() as s:
        # A live product's shelf copies (small/medium) outlive their TTL: never fall back to originals.
        await s.execute(
            update(ImageCacheEntry)
            .where(ImageCacheEntry.content_hash == img2.content_hash)
            .values(expires_at=func.now() - timedelta(seconds=1))
        )
        await s.commit()
        settings = await load_image_settings(s)
        await ImageCache(s, env["storage"], settings).cleanup()
        await s.commit()
        assert (
            await s.scalar(select(func.count()).where(ImageCacheEntry.content_hash == img2.content_hash)) == 2
        )
        cache = ImageCache(s, env["storage"], settings)
        assert await cache.lookup(img2.content_hash, "small") is not None  # expired but on disk: a hit

        # img1's product is hidden -> its expired copies are removed by TTL.
        await s.execute(update(Product).where(Product.id == pid1).values(status=ProductStatus.HIDDEN))
        await s.execute(
            update(ImageCacheEntry)
            .where(ImageCacheEntry.content_hash == img1.content_hash)
            .values(expires_at=func.now() - timedelta(seconds=1))
        )
        await s.commit()
        result = await ImageCache(s, env["storage"], settings).cleanup()
        await s.commit()
        assert result.expired_removed >= 2
        assert (
            await s.scalar(select(func.count()).where(ImageCacheEntry.content_hash == img1.content_hash)) == 0
        )

        # Tiny limit -> LRU evicts until under 90%.
        tiny = settings.model_copy(update={"cache_max_gb": 1e-9})
        result = await ImageCache(s, env["storage"], tiny).cleanup()
        await s.commit()
        assert result.lru_removed >= 1
        assert (
            await s.scalar(select(func.count()).where(ImageCacheEntry.content_hash == img2.content_hash)) == 0
        )

    # Cache cleared -> regenerated from the provider URL on next processing.
    again = await _process(sessionmaker, env, pid2)
    async with sessionmaker() as s:
        assert (
            await s.scalar(select(func.count()).where(ImageCacheEntry.content_hash == again.content_hash))
            == 2
        )


async def test_admin_image_endpoints(
    sessionmaker: Any, env: dict[str, Any], client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    pid = await _product_with_images(sessionmaker, 700_008)
    img = await _process(sessionmaker, env, pid)
    h = admin_headers

    listed = (await client.get(f"{API}/admin/images", params={"product_id": str(pid)}, headers=h)).json()
    assert listed["total"] == 1 and listed["items"][0]["provider_image_url"].startswith("https://")
    # "broken" = invalid, inaccessible or failed (the dashboard's count); an approved image is not
    ok = {"product_id": str(pid), "broken": "true"}
    assert (await client.get(f"{API}/admin/images", params=ok, headers=h)).json()["total"] == 0
    async with sessionmaker() as s:
        row = await s.get(ProductImage, img.id)
        row.quality_status, row.error_message = QualityStatus.INACCESSIBLE, "HTTP 404"  # type: ignore[union-attr]
        await s.commit()
    reasons = (await client.get(f"{API}/admin/images/problems", headers=h)).json()
    assert {"reason": "HTTP 404", "count": reasons[0]["count"], "hosts": reasons[0]["hosts"]} in reasons
    assert any(r["reason"] == "HTTP 404" and r["count"] >= 1 and r["hosts"] for r in reasons)
    assert (await client.get(f"{API}/admin/images", params=ok, headers=h)).json()["total"] == 1

    stats = (await client.get(f"{API}/admin/images/cache/stats", headers=h)).json()
    assert stats["entries"] >= 2 and stats["usage_bytes"] > 0

    s1 = (await client.get(f"{API}/admin/images/settings", headers=h)).json()
    assert s1["webp_quality"] == 85
    s2 = await client.put(f"{API}/admin/images/settings", headers=h, json={"webp_quality": 70})
    assert s2.status_code == 200 and s2.json()["webp_quality"] == 70
    bad = await client.put(f"{API}/admin/images/settings", headers=h, json={"eager_variants": ["nope"]})
    assert bad.status_code == 400
    await client.put(f"{API}/admin/images/settings", headers=h, json={"webp_quality": 85})

    prim = await client.patch(
        f"{API}/admin/images/{img.id}", headers=h, json={"is_primary": True, "alt_text": "Front"}
    )
    assert prim.json()["is_primary"] is True and prim.json()["alt_text"] == "Front"

    order = await client.put(
        f"{API}/admin/products/{pid}/images/order", headers=h, json={"image_ids": [str(img.id)]}
    )
    assert order.status_code == 200
    wrong = await client.put(
        f"{API}/admin/products/{pid}/images/order", headers=h, json={"image_ids": [str(uuid.uuid4())]}
    )
    assert wrong.status_code == 400

    re = await client.post(f"{API}/admin/images/{img.id}/reprocess", headers=h)
    assert re.status_code == 202
    before = len(env["sent"])
    bulk = await client.post(f"{API}/admin/images/reprocess", headers=h, json={"image_ids": [str(img.id)]})
    assert bulk.status_code == 202 and bulk.json() == {"queued": 1}
    every = await client.post(
        f"{API}/admin/images/reprocess", headers=h, json={"all_matching": True, "product_id": str(pid)}
    )
    assert every.status_code == 202 and every.json()["queued"] >= 1
    assert len(env["sent"]) - before == 1 + every.json()["queued"]
    both = await client.post(
        f"{API}/admin/images/reprocess", headers=h, json={"all_matching": True, "image_ids": [str(img.id)]}
    )
    assert both.status_code == 422
    cl = await client.post(f"{API}/admin/images/cache/cleanup", headers=h, json={"clear_all": False})
    assert cl.status_code == 202
    names = [n for n, _, _ in env["sent"]]
    assert any(n.endswith("process_image") for n in names) and any(n.endswith("cleanup_cache") for n in names)


async def test_settings_change_creates_new_cache_keys(sessionmaker: Any, env: dict[str, Any]) -> None:
    pid = await _product_with_images(sessionmaker, 700_009)
    img = await _process(sessionmaker, env, pid)
    async with sessionmaker() as s:
        await update_image_settings(s, ImageSettingsUpdate(webp_quality=60))
        await s.commit()
    try:
        await _process(sessionmaker, env, pid)  # old-quality files no longer match -> re-render
        assert env["cdn"].calls == 2
        async with sessionmaker() as s:
            n = await s.scalar(select(func.count()).where(ImageCacheEntry.content_hash == img.content_hash))
        assert n == 4  # 2 variants x 2 quality settings; old ones age out via TTL
    finally:
        async with sessionmaker() as s:
            await update_image_settings(s, ImageSettingsUpdate(webp_quality=85))
            await s.commit()


AVIF_ACCEPT = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"


def test_accepts_avif() -> None:
    from app.api.v1.public.media import accepts_avif

    assert accepts_avif(AVIF_ACCEPT)
    assert accepts_avif("image/webp, image/avif;q=0.9")
    assert not accepts_avif("image/webp,*/*")
    assert not accepts_avif("image/avif;q=0, image/webp")
    assert not accepts_avif(None)


async def test_avif_negotiated_on_demand(sessionmaker: Any, env: dict[str, Any], client: AsyncClient) -> None:
    from PIL import Image

    pid = await _product_with_images(sessionmaker, 700_009)
    img = await _process(sessionmaker, env, pid)  # eager: WebP only

    plain = await client.get(f"{API}/media/{img.id}/medium", headers={"Accept": "image/webp,*/*"})
    assert plain.headers["content-type"] == "image/webp" and plain.headers["vary"].startswith("Accept")
    assert not any(kw.get("formats") == ["avif"] for n, _, kw in env["sent"] if n.endswith("process_image"))

    # AVIF-capable browser, not built yet: WebP now + AVIF job queued.
    first = await client.get(f"{API}/media/{img.id}/medium", headers={"Accept": AVIF_ACCEPT})
    assert first.headers["content-type"] == "image/webp"
    assert any(kw == {"variants": ["medium"], "formats": ["avif"]} for n, _, kw in env["sent"])

    await _process(sessionmaker, env, pid, variants=["medium"], formats=["avif"])
    assert env["cdn"].calls == 2  # AVIF built from the source (WebP isn't re-encoded)
    avif = await client.get(f"{API}/media/{img.id}/medium", headers={"Accept": AVIF_ACCEPT})
    assert avif.status_code == 200 and avif.headers["content-type"] == "image/avif"
    assert avif.headers["vary"].startswith("Accept") and avif.headers["etag"] != plain.headers["etag"]
    decoded = Image.open(io.BytesIO(avif.content))
    assert decoded.format == "AVIF" and max(decoded.size) == 500
    assert len(avif.content) < len(plain.content)  # the point of AVIF

    # Same content again for a WebP-only client; and AVIF can be switched off by the admin.
    assert (await client.get(f"{API}/media/{img.id}/medium")).headers["content-type"] == "image/webp"
    async with sessionmaker() as s:
        await update_image_settings(s, ImageSettingsUpdate(avif_enabled=False))
        await s.commit()
    off = await client.get(f"{API}/media/{img.id}/medium", headers={"Accept": AVIF_ACCEPT})
    assert off.headers["content-type"] == "image/webp"


async def test_warm_shelf_finds_missing_copies(
    sessionmaker: Any, env: dict[str, Any], monkeypatch: Any
) -> None:
    """The hourly warm-up queues live images whose small/medium copies are gone, and only those."""
    from app.modules.images import tasks

    monkeypatch.setattr(tasks, "get_storage", lambda: env["storage"])
    pid = await _product_with_images(sessionmaker, 700_020)
    img = await _process(sessionmaker, env, pid, formats=["webp", "avif"])
    async with sessionmaker() as s:
        assert str(img.id) not in await tasks.find_cold_shelf_images(s, 100_000)
        await s.execute(delete(ImageCacheEntry).where(ImageCacheEntry.content_hash == img.content_hash))
        await s.commit()
        assert str(img.id) in await tasks.find_cold_shelf_images(s, 100_000)
        # Hidden product: nobody sees it, nothing to warm.
        await s.execute(update(Product).where(Product.id == pid).values(status=ProductStatus.HIDDEN))
        await s.commit()
        assert str(img.id) not in await tasks.find_cold_shelf_images(s, 100_000)


async def test_low_resolution_photo_is_enhanced_not_served_tiny(
    sessionmaker: Any, env: dict[str, Any], client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 200 px vendor photo (below the 300 px floor) is upscaled 2x as a last resort: it becomes
    approved, keeps the note, gets its own content hash and variants made from the bigger picture."""
    from PIL import Image as PILImage

    from app.modules.images import enhance

    monkeypatch.setattr(enhance, "available", lambda: True)
    monkeypatch.setattr(
        enhance,
        "enhance_2x",
        lambda im: im.convert("RGB").resize((im.width * 2, im.height * 2), PILImage.Resampling.LANCZOS),
    )
    env["cdn"].size = 200
    pid = await _product_with_images(sessionmaker, 700_030)
    img = await _process(sessionmaker, env, pid)
    assert img.quality_status == QualityStatus.APPROVED
    assert (img.original_width, img.original_height) == (400, 400)
    assert img.error_message == "enhanced 2x from 200x200"
    served = await client.get(f"{API}/media/{img.id}/small")
    assert served.status_code == 200
    assert (
        PILImage.open(io.BytesIO(served.content)).width == 300
    )  # a full 300 px copy; the original had only 200

    # Model missing (or feature off): the photo stays low resolution, exactly as before.
    monkeypatch.setattr(enhance, "available", lambda: False)
    pid2 = await _product_with_images(sessionmaker, 700_031)
    plain = await _process(sessionmaker, env, pid2)
    assert plain.quality_status == QualityStatus.LOW_RESOLUTION and (
        plain.original_width,
        plain.original_height,
    ) == (200, 200)

    # Too small to ever reach the floor even doubled (120 -> 240): left alone, not blown up.
    monkeypatch.setattr(enhance, "available", lambda: True)
    env["cdn"].size = 120
    pid3 = await _product_with_images(sessionmaker, 700_032)
    tiny = await _process(sessionmaker, env, pid3)
    assert tiny.quality_status == QualityStatus.LOW_RESOLUTION and tiny.original_width == 120
