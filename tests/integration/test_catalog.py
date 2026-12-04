"""Phase 3: sync -> normalize -> canonical catalog, duplicate detection, pricing history, APIs.

Each test uses its own `catalog_seed` range so tests don't match each other's products.
"""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import func, select

from app.modules.catalog.models import Product, ProductStatus
from app.modules.catalog.normalizer import Normalizer, NormalizeStats
from app.modules.pricing.models import PriceHistory
from app.modules.providers.models import SyncTrigger, SyncType
from app.modules.providers.repository import ProviderRepository
from app.modules.providers.schemas import ProviderCreate
from app.modules.providers.service import ProviderService
from app.modules.providers.sync_engine import SyncEngine

API = "/api/v1"
# Mock catalog: product n has variants when n % 4 == 0 (3 sizes), otherwise a single variant.


async def _provider(sm: Any, **config: Any) -> uuid.UUID:
    async with sm() as s:
        svc = ProviderService(ProviderRepository(s))
        p = await svc.create(
            ProviderCreate(code=f"p_{uuid.uuid4().hex[:8]}", name="Prov", adapter_key="mock")
        )
        await svc.set_credentials(p.id, config)
        await s.commit()
        return p.id


async def _reconfigure(sm: Any, pid: uuid.UUID, **config: Any) -> None:
    async with sm() as s:
        await ProviderService(ProviderRepository(s)).set_credentials(pid, config)
        await s.commit()


async def _sync_and_normalize(sm: Any, pid: uuid.UUID) -> NormalizeStats:
    async with sm() as s:
        job = await ProviderService(ProviderRepository(s)).start_job(pid, SyncType.FULL, SyncTrigger.MANUAL)
        await s.commit()
    await SyncEngine(sm).run(job.id)
    return await Normalizer(sm).run(pid)


async def _products_for(sm: Any, pid: uuid.UUID) -> list[Product]:
    from app.modules.catalog.models import ProductOffer, ProductVariant

    async with sm() as s:
        rows = await s.scalars(
            select(Product)
            .join(ProductVariant, ProductVariant.product_id == Product.id)
            .join(ProductOffer, ProductOffer.variant_id == ProductVariant.id)
            .where(ProductOffer.provider_id == pid)
            .distinct()
        )
        return list(rows)


async def test_normalize_creates_catalog_and_is_idempotent(sessionmaker: Any) -> None:
    pid = await _provider(sessionmaker, product_count=8, catalog_seed=100_000, id_prefix="A")
    stats = await _sync_and_normalize(sessionmaker, pid)
    # seeds 100000..100007: 100000 and 100004 have 3 variants -> 2*3 + 6 = 12 offers
    assert (stats.processed, stats.products_created, stats.offers_created) == (8, 8, 12)
    assert stats.errors == 0

    products = await _products_for(sessionmaker, pid)
    assert len(products) == 8
    assert all(p.status == ProductStatus.ACTIVE and p.offer_count >= 1 and p.min_price for p in products)

    again = await Normalizer(sessionmaker).run(pid)
    assert again.processed == 0

    # Same data re-synced -> raw unchanged -> nothing to normalize.
    assert (await _sync_and_normalize(sessionmaker, pid)).processed == 0


async def test_second_provider_auto_merges_by_barcode(sessionmaker: Any) -> None:
    a = await _provider(sessionmaker, product_count=5, catalog_seed=200_000, id_prefix="A")
    await _sync_and_normalize(sessionmaker, a)

    b = await _provider(sessionmaker, product_count=5, catalog_seed=200_000, id_prefix="B", price_factor=0.5)
    stats = await _sync_and_normalize(sessionmaker, b)
    assert stats.products_created == 0
    assert stats.auto_matched == stats.offers_created == 9  # 2 products x 3 sizes + 3 singles

    products = await _products_for(sessionmaker, b)
    assert len(products) == 5
    assert all(p.offer_count >= 2 for p in products)
    # Same canonical rows as provider A, and the cheaper provider now sets min_price.
    assert {p.id for p in products} == {p.id for p in await _products_for(sessionmaker, a)}


async def test_uncertain_match_goes_to_review_and_approve_merges(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    a = await _provider(
        sessionmaker, product_count=3, catalog_seed=300_001, id_prefix="A", include_barcodes=False
    )
    await _sync_and_normalize(sessionmaker, a)
    # Same brand, slightly different title, different SKU scheme, no barcodes -> review band.
    b = await _provider(
        sessionmaker,
        product_count=3,
        catalog_seed=300_001,
        id_prefix="B",
        include_barcodes=False,
        sku_prefix="OTHER",
        title_suffix=" Plus",
    )
    stats = await _sync_and_normalize(sessionmaker, b)
    assert stats.products_created == 3 and stats.auto_matched == 0
    assert stats.review_candidates >= 1

    r = await client.get(f"{API}/admin/match-candidates", headers=admin_headers, params={"limit": 200})
    assert r.status_code == 200
    mine = [c for c in r.json()["items"] if c["source_product"]["title"].endswith(" Plus")]
    assert mine
    cand = max(mine, key=lambda c: c["confidence"])
    assert 0.6 <= cand["confidence"] < 0.9

    approved = await client.post(f"{API}/admin/match-candidates/{cand['id']}/approve", headers=admin_headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"

    async with sessionmaker() as s:
        src = await s.get(Product, uuid.UUID(cand["source_product"]["id"]))
        tgt = await s.get(Product, uuid.UUID(cand["target_product"]["id"]))
        assert src.status == ProductStatus.MERGED and src.merged_into_id == tgt.id
        assert tgt.offer_count == 2

    # Old slug keeps working: resolves to the merged-into product.
    detail = await client.get(f"{API}/products/{cand['source_product']['slug']}")
    assert detail.status_code == 200 and detail.json()["id"] == str(tgt.id)

    again = await client.post(f"{API}/admin/match-candidates/{cand['id']}/approve", headers=admin_headers)
    assert again.status_code == 409


async def test_price_history_and_removed_products(sessionmaker: Any) -> None:
    pid = await _provider(sessionmaker, product_count=3, catalog_seed=400_001, id_prefix="A")
    await _sync_and_normalize(sessionmaker, pid)

    await _reconfigure(sessionmaker, pid, product_count=3, catalog_seed=400_001, id_prefix="A", revision=2)
    stats = await _sync_and_normalize(sessionmaker, pid)
    assert stats.offers_updated == 3 and stats.offers_created == 0

    async with sessionmaker() as s:
        history_rows = await s.scalar(
            select(func.count()).select_from(PriceHistory).where(PriceHistory.offer_id.in_(_offer_ids(pid)))
        )
        assert history_rows == 6  # initial + changed, for 3 offers

    await _reconfigure(sessionmaker, pid, product_count=2, catalog_seed=400_001, id_prefix="A", revision=2)
    stats = await _sync_and_normalize(sessionmaker, pid)
    assert stats.offers_deactivated == 1
    statuses = sorted(p.status for p in await _products_for(sessionmaker, pid))
    assert statuses == [ProductStatus.ACTIVE, ProductStatus.ACTIVE, ProductStatus.INACTIVE]


def _offer_ids(pid: uuid.UUID) -> Any:
    from app.modules.catalog.models import ProductOffer

    return select(ProductOffer.id).where(ProductOffer.provider_id == pid)


async def test_admin_locked_fields_survive_sync(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    pid = await _provider(sessionmaker, product_count=1, catalog_seed=500_001, id_prefix="A")
    await _sync_and_normalize(sessionmaker, pid)
    product = (await _products_for(sessionmaker, pid))[0]

    r = await client.patch(
        f"{API}/admin/products/{product.id}", headers=admin_headers, json={"title": "Curated Title"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["locked_fields"] == ["title"]

    # Provider changes its data; the locked title must not be overwritten.
    await _reconfigure(
        sessionmaker,
        pid,
        product_count=1,
        catalog_seed=500_001,
        id_prefix="A",
        title_suffix=" New",
        revision=3,
    )
    await _sync_and_normalize(sessionmaker, pid)
    async with sessionmaker() as s:
        assert (await s.get(Product, product.id)).title == "Curated Title"

    hidden = await client.patch(
        f"{API}/admin/products/{product.id}", headers=admin_headers, json={"hidden": True}
    )
    assert hidden.json()["status"] == "hidden"
    assert (await client.get(f"{API}/products/{product.id}")).status_code == 404
    admin_view = await client.get(f"{API}/admin/products/{product.id}", headers=admin_headers)
    assert admin_view.status_code == 200  # admins still see hidden products
    d = admin_view.json()
    assert d["status"] == "hidden" and d["locked_fields"] == ["title"] and d["offers"] and d["variants"]
    assert (await client.get(f"{API}/admin/products/{product.id}")).status_code == 401


async def test_public_catalog_api(sessionmaker: Any, client: AsyncClient) -> None:
    pid = await _provider(sessionmaker, product_count=6, catalog_seed=600_000, id_prefix="A")
    await _sync_and_normalize(sessionmaker, pid)

    page = (await client.get(f"{API}/products", params={"q": "Gadget 60000", "limit": 50})).json()
    assert page["total"] == 6
    item = page["items"][0]
    assert {"id", "slug", "title", "brand", "category", "min_price", "in_stock", "image_url"} <= item.keys()

    brand_slug = item["brand"]["slug"]
    by_brand = (await client.get(f"{API}/products", params={"q": "Gadget 60000", "brand": brand_slug})).json()
    assert by_brand["total"] >= 1 and all(i["brand"]["slug"] == brand_slug for i in by_brand["items"])

    root = item["category"]["path"].split("/")[0]
    by_cat = (await client.get(f"{API}/products", params={"q": "Gadget 60000", "category": root})).json()
    assert by_cat["total"] >= 1

    asc = (await client.get(f"{API}/products", params={"q": "Gadget 60000", "sort": "price_asc"})).json()
    prices = [float(i["min_price"]) for i in asc["items"]]
    assert prices == sorted(prices)

    detail = (await client.get(f"{API}/products/{item['slug']}")).json()
    assert detail["variants"] and detail["offers"]
    assert detail["image_url"]  # provider URL until the image pipeline has run
    assert "external_product_id" not in detail["offers"][0]  # provider internals stay admin-only

    offers = await client.get(f"{API}/products/{item['id']}/offers")
    assert offers.status_code == 200 and offers.json()

    assert (await client.get(f"{API}/brands")).status_code == 200
    assert (await client.get(f"{API}/categories")).status_code == 200
    assert (await client.get(f"{API}/products/does-not-exist")).status_code == 404
