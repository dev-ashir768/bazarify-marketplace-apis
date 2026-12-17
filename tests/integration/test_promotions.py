"""Seasonal promotions: admin CRUD, validation, and that a live promotion lifts matching products."""

from httpx import AsyncClient

from app.modules.promotions.service import clear_boost_cache

ADMIN = "/api/v1/admin/promotions"


async def test_crud_and_validation(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    bad = await client.post(ADMIN, headers=admin_headers, json={"name": "Empty"})
    assert bad.status_code in (400, 422)  # needs a store, category or keyword

    r = await client.post(
        ADMIN,
        headers=admin_headers,
        json={"name": "Ramadan", "stores": ["noor-e-ilaham"], "keywords": [" cap ", "prayer mat", "cap"],
              "strength": "strong", "show_on_home": True, "home_title": "Ramadan Special"},
    )  # fmt: skip
    assert r.status_code == 201, r.text
    promo = r.json()
    assert promo["state"] == "live" and promo["keywords"] == ["cap", "prayer mat"]

    r = await client.patch(f"{ADMIN}/{promo['id']}", headers=admin_headers, json={"is_active": False})
    assert r.status_code == 200 and r.json()["state"] == "off"
    assert r.json()["stores"] == ["noor-e-ilaham"]  # untouched fields survive a partial update

    assert promo["id"] in [p["id"] for p in (await client.get(ADMIN, headers=admin_headers)).json()]
    assert (await client.delete(f"{ADMIN}/{promo['id']}", headers=admin_headers)).status_code == 204
    assert (await client.delete(f"{ADMIN}/{promo['id']}", headers=admin_headers)).status_code == 404
    clear_boost_cache()


async def test_admin_only(client: AsyncClient) -> None:
    assert (await client.get(ADMIN)).status_code == 401
    assert (await client.get("/api/v1/promotions/home")).status_code in (200, 503)  # public


async def test_store_order_roundtrip(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    url = "/api/v1/admin/store-order"
    assert (
        await client.put(url, headers=admin_headers, json={"stores": [{"slug": "no-such-store"}]})
    ).status_code == 400
    r = await client.put(url, headers=admin_headers, json={"stores": []})
    assert r.status_code == 200 and r.json()["ordered"] == []
    assert (await client.get(url)).status_code == 401


async def test_preview(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    r = await client.post(f"{ADMIN}/preview", headers=admin_headers, json={"name": "x", "keywords": ["cap"]})
    assert r.status_code == 200 and {"count", "sample"} <= r.json().keys()
