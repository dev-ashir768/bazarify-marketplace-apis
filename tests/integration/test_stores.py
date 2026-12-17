"""Stores: sync from providers, offer linking, closing/reopening, admin hide, checkout effect."""

import secrets
import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import func, select

from app.modules.catalog.models import Category, Product, ProductOffer
from app.modules.providers.repository import ProviderRepository
from app.modules.providers.schemas import ProviderCreate
from app.modules.providers.service import ProviderService
from app.modules.search.documents import build_documents
from app.modules.stores.models import Store, StoreStatus
from tests.integration.test_catalog import _products_for, _sync_and_normalize

API = "/api/v1"


async def _setup(sm: Any, **cfg: Any) -> tuple[uuid.UUID, dict[str, Any]]:
    prefix = f"ST{uuid.uuid4().hex[:6]}"
    config = {
        "product_count": 6,
        "catalog_seed": 3_000_000 + secrets.randbelow(10**5) * 10,
        "id_prefix": prefix,
        "store_count": 2,
        **cfg,
    }
    async with sm() as s:
        svc = ProviderService(ProviderRepository(s))
        p = await svc.create(
            ProviderCreate(code=f"s_{prefix.lower()}", name="Mall Provider", adapter_key="mock")
        )
        await svc.set_credentials(p.id, config)
        await s.commit()
    await _sync_and_normalize(sm, p.id)
    return p.id, config


async def _reconfigure(sm: Any, pid: uuid.UUID, config: dict[str, Any]) -> None:
    async with sm() as s:
        await ProviderService(ProviderRepository(s)).set_credentials(pid, config)
        await s.commit()
    await _sync_and_normalize(sm, pid)


async def _stores(sm: Any, prefix: str) -> dict[str, Store]:
    async with sm() as s:
        rows = await s.scalars(select(Store).where(Store.name.like(f"%{prefix}")))
        return {st.name.split()[1]: st for st in rows}  # "Store 0 <prefix>" -> "0"


async def _active_offers(sm: Any, store_id: uuid.UUID) -> int:
    async with sm() as s:
        return int(
            await s.scalar(
                select(func.count()).where(
                    ProductOffer.store_id == store_id, ProductOffer.is_active.is_(True)
                )
            )
            or 0
        )


async def test_sync_link_and_storefront(sessionmaker: Any, client: AsyncClient) -> None:
    pid, cfg = await _setup(sessionmaker)
    stores = await _stores(sessionmaker, cfg["id_prefix"])
    assert set(stores) == {"0", "1"} and all(s.status == StoreStatus.ACTIVE for s in stores.values())
    assert await _active_offers(sessionmaker, stores["0"].id) > 0

    listed = (await client.get(f"{API}/stores", params={"q": cfg["id_prefix"]})).json()
    assert listed["total"] == 2 and all(i["product_count"] == 3 for i in listed["items"])
    page = await client.get(f"{API}/stores/{stores['0'].slug}")
    assert page.status_code == 200 and page.json()["city"] == "Lahore"

    product = (await _products_for(sessionmaker, pid))[0]
    offers = (await client.get(f"{API}/products/{product.id}/offers")).json()
    assert offers[0]["store"]["name"].startswith("Store ")  # "sold by"

    async with sessionmaker() as s:
        docs, _ = await build_documents(s, [product.id])
    assert docs[0]["stores"] and docs[0]["stores"][0] in {st.slug for st in stores.values()}


async def test_provider_closes_and_reopens_store(sessionmaker: Any, client: AsyncClient) -> None:
    pid, cfg = await _setup(sessionmaker)
    store1 = (await _stores(sessionmaker, cfg["id_prefix"]))["1"]
    before = await _active_offers(sessionmaker, store1.id)
    assert before > 0

    await _reconfigure(sessionmaker, pid, {**cfg, "closed_stores": [1]})
    closed = (await _stores(sessionmaker, cfg["id_prefix"]))["1"]
    assert closed.status == StoreStatus.CLOSED and await _active_offers(sessionmaker, store1.id) == 0
    assert (await client.get(f"{API}/stores/{store1.slug}")).status_code == 404

    await _reconfigure(sessionmaker, pid, {**cfg, "closed_stores": []})
    assert (await _stores(sessionmaker, cfg["id_prefix"]))["1"].status == StoreStatus.ACTIVE
    assert await _active_offers(sessionmaker, store1.id) == before


async def test_admin_hide_survives_sync_and_blocks_checkout(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    pid, cfg = await _setup(sessionmaker)
    store0 = (await _stores(sessionmaker, cfg["id_prefix"]))["0"]
    before = await _active_offers(sessionmaker, store0.id)
    async with sessionmaker() as s:
        variant = await s.scalar(
            select(ProductOffer.variant_id).where(ProductOffer.store_id == store0.id).limit(1)
        )

    r = await client.patch(
        f"{API}/admin/stores/{store0.id}",
        headers=admin_headers,
        json={"hidden": True, "name": "Curated Store"},
    )
    assert r.status_code == 200 and r.json()["status"] == "hidden" and "name" in r.json()["locked_fields"]
    assert await _active_offers(sessionmaker, store0.id) == 0
    quote = (
        await client.post(
            f"{API}/checkout/quote", json={"items": [{"variant_id": str(variant), "quantity": 1}]}
        )
    ).json()
    assert quote["problems"][0]["reason"] == "unavailable"

    # A provider update must neither reactivate hidden-store offers nor rename the store.
    await _reconfigure(sessionmaker, pid, {**cfg, "revision": 2})
    assert await _active_offers(sessionmaker, store0.id) == 0
    async with sessionmaker() as s:
        assert (await s.get(Store, store0.id)).name == "Curated Store"

    r = await client.patch(f"{API}/admin/stores/{store0.id}", headers=admin_headers, json={"hidden": False})
    assert r.json()["status"] == "active" and await _active_offers(sessionmaker, store0.id) == before

    admin_list = (
        await client.get(f"{API}/admin/stores", headers=admin_headers, params={"provider_id": str(pid)})
    ).json()
    assert admin_list["total"] == 2 and all(i["listed_by_provider"] for i in admin_list["items"])


async def test_storefront_hides_empty_stores(sessionmaker: Any, client: AsyncClient) -> None:
    """A store with nothing to buy yet (just imported) stays off the public list; admins still see it."""
    _, cfg = await _setup(sessionmaker)
    tag = uuid.uuid4().hex[:8]
    async with sessionmaker() as s:
        s.add(Store(slug=f"empty-{tag}", name=f"Empty {tag}", status=StoreStatus.ACTIVE))
        await s.commit()

    listed = (await client.get(f"{API}/stores", params={"limit": 100})).json()
    names = {i["name"] for i in listed["items"]}
    assert f"Empty {tag}" not in names
    assert any(n.endswith(cfg["id_prefix"]) for n in names)  # stores with products stay
    assert all(i["product_count"] > 0 for i in listed["items"])


async def test_categories_count_and_hide_empty(sessionmaker: Any, client: AsyncClient) -> None:
    pid, _ = await _setup(sessionmaker)
    tag = uuid.uuid4().hex[:6]
    product = (await _products_for(sessionmaker, pid))[0]
    parent, child, empty = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with sessionmaker() as s:
        s.add(Category(id=parent, name="Parent", slug=f"p{tag}", path=f"p{tag}"))
        await s.flush()
        s.add_all(
            [
                Category(id=child, parent_id=parent, name="Child", slug="c", path=f"p{tag}/c"),
                Category(id=empty, name="Empty", slug=f"e{tag}", path=f"e{tag}"),
            ]
        )
        await s.flush()
        (await s.get(Product, product.id)).category_id = child  # type: ignore[union-attr]
        await s.commit()

    everything = {c["id"]: c for c in (await client.get(f"{API}/categories")).json()}
    assert everything[str(empty)]["product_count"] == 0  # admins still list every category
    assert everything[str(child)]["product_count"] == 1
    assert everything[str(parent)]["product_count"] == 1  # a parent counts its subcategories

    shown = {
        c["id"] for c in (await client.get(f"{API}/categories", params={"only_with_products": True})).json()
    }
    assert {str(parent), str(child)} <= shown and str(empty) not in shown


async def test_inactive_vendor_leaves_storefront(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    """Turning a vendor off hides its offers and stores; turning it on restores exactly those offers,
    while a store the admin hid stays hidden."""
    pid, cfg = await _setup(sessionmaker)
    stores = await _stores(sessionmaker, cfg["id_prefix"])
    s0, s1 = stores["0"], stores["1"]
    before0, before1 = await _active_offers(sessionmaker, s0.id), await _active_offers(sessionmaker, s1.id)
    assert before0 > 0 and before1 > 0
    await client.patch(f"{API}/admin/stores/{s1.id}", headers=admin_headers, json={"hidden": True})

    r = await client.patch(f"{API}/admin/providers/{pid}", headers=admin_headers, json={"is_active": False})
    assert r.status_code == 200 and r.json()["is_active"] is False
    assert await _active_offers(sessionmaker, s0.id) == 0
    public = {i["name"] for i in (await client.get(f"{API}/stores", params={"limit": 100})).json()["items"]}
    assert not any(n.endswith(cfg["id_prefix"]) for n in public)

    await client.patch(f"{API}/admin/providers/{pid}", headers=admin_headers, json={"is_active": True})
    assert await _active_offers(sessionmaker, s0.id) == before0
    assert await _active_offers(sessionmaker, s1.id) == 0  # still hidden by the admin
    await client.patch(f"{API}/admin/stores/{s1.id}", headers=admin_headers, json={"hidden": False})
    assert await _active_offers(sessionmaker, s1.id) == before1
