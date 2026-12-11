"""Admin categories: create/delete, store default category (applied now and on sync), bulk assign."""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select

from app.modules.catalog.models import Product, ProductOffer, ProductVariant
from tests.integration.test_stores import _reconfigure, _setup, _stores

API = "/api/v1/admin"


async def _cat(
    client: AsyncClient, h: dict[str, str], name: str, parent: str | None = None
) -> dict[str, Any]:
    r = await client.post(f"{API}/categories", headers=h, json={"name": name, "parent_id": parent})
    assert r.status_code == 201, r.text
    return r.json()


async def _store_products(sm: Any, store_id: uuid.UUID) -> dict[uuid.UUID, Product]:
    async with sm() as s:
        rows = await s.scalars(
            select(Product)
            .join(ProductVariant, ProductVariant.product_id == Product.id)
            .join(ProductOffer, ProductOffer.variant_id == ProductVariant.id)
            .where(ProductOffer.store_id == store_id)
        )
        return {p.id: p for p in rows.unique()}


async def test_create_and_delete(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    tag = uuid.uuid4().hex[:6]
    top = await _cat(client, admin_headers, f"Fragrances {tag}")
    child = await _cat(client, admin_headers, "  Men's   Perfume ", top["id"])
    assert child["path"] == f"{top['path']}/men-s-perfume" and child["name"] == "Men's Perfume"
    dup = await client.post(
        f"{API}/categories", headers=admin_headers, json={"name": "Men's Perfume", "parent_id": top["id"]}
    )
    assert dup.status_code == 409
    assert (await client.delete(f"{API}/categories/{top['id']}", headers=admin_headers)).status_code == 409
    assert (await client.delete(f"{API}/categories/{child['id']}", headers=admin_headers)).status_code == 204
    assert (await client.delete(f"{API}/categories/{top['id']}", headers=admin_headers)).status_code == 204


async def test_store_default_and_bulk(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    h = admin_headers
    pid, cfg = await _setup(sessionmaker, with_categories=False)
    stores = await _stores(sessionmaker, cfg["id_prefix"])
    s0, s1 = stores["0"], stores["1"]
    perfumes = await _cat(client, h, f"Perfumes {uuid.uuid4().hex[:6]}")
    watches = await _cat(client, h, f"Watches {uuid.uuid4().hex[:6]}")

    # Store default: applied right away to the store's products...
    r = await client.patch(f"{API}/stores/{s0.id}", headers=h, json={"default_category_id": perfumes["id"]})
    assert r.status_code == 200 and r.json()["default_category_id"] == perfumes["id"]
    in_s0 = await _store_products(sessionmaker, s0.id)
    assert in_s0 and all(str(p.category_id) == perfumes["id"] for p in in_s0.values())
    assert all(p.category_id is None for p in (await _store_products(sessionmaker, s1.id)).values())

    # ...bulk assign moves one product to Watches and locks it...
    one = next(iter(in_s0))
    r = await client.post(
        f"{API}/products/bulk-category",
        headers=h,
        json={"product_ids": [str(one)], "category_id": watches["id"]},
    )
    assert r.json() == {"updated": 1}

    # ...and sync keeps both: the default for the rest, the hand-set one for it.
    await _reconfigure(sessionmaker, pid, {**cfg, "revision": 2})
    after = await _store_products(sessionmaker, s0.id)
    assert str(after[one].category_id) == watches["id"] and "category_id" in after[one].locked_fields
    assert all(str(p.category_id) == perfumes["id"] for k, p in after.items() if k != one)

    listed = (
        await client.get(
            f"{API}/products", headers=h, params={"store_id": str(s0.id), "category_id": watches["id"]}
        )
    ).json()
    assert [i["id"] for i in listed["items"]] == [str(one)]
    unc = (
        await client.get(f"{API}/products", headers=h, params={"store_id": str(s1.id), "uncategorized": True})
    ).json()
    assert unc["total"] == len(await _store_products(sessionmaker, s1.id))

    # Reset: unlocked, back to the store default.
    await client.post(
        f"{API}/products/bulk-category", headers=h, json={"product_ids": [str(one)], "category_id": None}
    )
    reset = (await _store_products(sessionmaker, s0.id))[one]
    assert str(reset.category_id) == perfumes["id"] and "category_id" not in reset.locked_fields

    # Clearing the default leaves products uncategorized.
    await client.patch(f"{API}/stores/{s0.id}", headers=h, json={"default_category_id": None})
    assert all(p.category_id is None for p in (await _store_products(sessionmaker, s0.id)).values())
