"""Orio: vendor directory -> stores -> import -> product sync, against a fake Orio API."""

import json
import secrets
import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import select

from app.core.config import get_settings
from app.core.crypto import decrypt_json
from app.modules.catalog.normalizer import Normalizer
from app.modules.providers.adapters.base import AdapterContext
from app.modules.providers.adapters.orio import client as orio_client
from app.modules.providers.adapters.orio.adapter import OrioAdapter, prices
from app.modules.providers.models import ProviderSyncJob
from app.modules.providers.repository import ProviderRepository
from app.modules.providers.sync_engine import SyncEngine
from app.modules.sources.models import SourceVendor
from app.modules.sources.service import SourceService
from tests.integration.test_catalog import _products_for

API = "/api/v1/admin/sources"
TOKEN = "mkp_test_token_123456"


class FakeOrio:
    def __init__(self) -> None:
        n = secrets.randbelow(900_000) + 100_000
        self.big, self.unnamed, self.empty = f"OR-{n}", f"OR-{n + 1}", f"OR-{n + 2}"
        self.store_a, self.store_b, self.store_c = n * 10 + 1, n * 10 + 2, n * 10 + 3
        self.calls: list[str] = []
        self.token = TOKEN
        self.products = {
            self.store_a: [self._p(i, self.big) for i in range(7)],
            self.store_b: [self._p(100 + i, self.big) for i in range(3)],
            self.store_c: [self._p(200, self.unnamed)],
        }

    def _p(self, i: int, acno: str) -> dict[str, Any]:
        n = int(acno.split("-")[1]) * 1000 + i
        return {
            "id": n, "acno": acno, "product_name": f"Oud Perfume {n} 50ml", "price": "1500.00",
            "sale_price": "1200.00" if i == 1 else "0.00", "on_sale": "Y" if i == 1 else "N",
            "compare_at_price": "2000.00" if i == 2 else "0.00", "inventory_policy": "0",
            "image": f"img {n}.jpg", "product_weight": "0.40", "sku_code": f"SKU-{i % 5}",
            "type": "variable" if i == 3 else "simple", "business_name": "ZamZam",
        }  # fmt: skip

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path.rsplit("/", 1)[-1]
        self.calls.append(path)
        if req.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(403, json={"status": 0, "message": "Unauthorized access!", "payload": []})
        body = json.loads(req.content or b"{}")
        if path == "brands":
            payload: list[dict[str, Any]] = [
                {"acno": self.big, "business_name": "ZamZam Perfumes"},
                {"acno": self.unnamed, "business_name": ""},
                {"acno": self.empty, "business_name": None},
                {"acno": "garbage", "business_name": "x"},
            ]
        elif path == "getbranddetail.php":
            stores = [
                {"customer_platform_id": self.store_a, "acno": self.big, "store": "zamzam.myshopify.com",
                 "website_name": "ZamZam Online", "shipment_count": 50, "product_count": 7},
                {"customer_platform_id": self.store_b, "acno": self.big, "store": "zz-outlet.myshopify.com",
                 "website_name": "ZamZam Outlet", "shipment_count": 5, "product_count": 3},
                {"customer_platform_id": self.store_c, "acno": self.unnamed, "store": "glamish.myshopify.com",
                 "website_name": "Glamish", "shipment_count": 2, "product_count": 1},
            ]  # fmt: skip
            payload = [s for s in stores if s["acno"] in body["acno"]]
        elif path == "getproducts.php":
            rows = self.products.get(body["customer_platform_id"][0], [])
            payload = rows[body["offset"] : body["offset"] + body["limit"]]
        else:
            return httpx.Response(404)
        return httpx.Response(200, json={"status": 1, "message": "Success", "payload": payload})


@pytest.fixture
def orio(monkeypatch: pytest.MonkeyPatch) -> FakeOrio:
    fake = FakeOrio()
    monkeypatch.setattr(orio_client, "default_transport", httpx.MockTransport(fake))
    return fake


def test_price_rules() -> None:
    assert prices({"price": "1500.00", "sale_price": "0.00", "compare_at_price": "0.00"}) == (
        Decimal("1500.00"),
        None,
    )
    assert prices({"price": "920", "compare_at_price": "1700", "sale_price": "0"}) == (
        Decimal("920.00"),
        Decimal("1700.00"),
    )
    assert prices({"price": "1500", "sale_price": "1200", "on_sale": "Y"}) == (
        Decimal("1200.00"),
        Decimal("1500.00"),
    )
    assert prices({"price": "1200", "sale_price": "1200", "on_sale": "Y"}) == (Decimal("1200.00"), None)
    assert prices({"price": "0.00"}) == (None, None)


def test_normalize_and_image_url() -> None:
    a = OrioAdapter(AdapterContext(base_url=None, config={"token": "t" * 12, "acno": "OR-06422"}))
    p = a.normalize("590952", {
        "id": 590952, "product_name": "  B-Superman  EDP 30ml ", "price": "1399.00", "sale_price": "0.00",
        "compare_at_price": "0.00", "image": "Superman 1.png", "product_weight": "0.40", "sku_code": "MSK-1",
        "type": "simple", "_store_id": 5254, "on_sale": "N",
    })  # fmt: skip
    assert p.title == "B-Superman EDP 30ml" and p.weight_grams == 400 and p.store_external_id == "5254"
    assert str(p.image_urls[0]) == "https://oms.getorio.com/uploads/OR-06422/Superman%201.png"
    assert p.variants[0].price == Decimal("1399.00") and p.variants[0].sku == "MSK-1"
    with pytest.raises(ValueError):
        a.normalize("1", {"id": 1, "product_name": "Free", "price": "0.00"})


async def test_directory_import_and_sync(
    client: AsyncClient,
    sessionmaker: Any,
    admin_headers: dict[str, str],
    orio: FakeOrio,
    sent_tasks: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = admin_headers
    monkeypatch.setattr(get_settings(), "orio_api_token", SecretStr(TOKEN))  # ORIO_API_TOKEN in .env
    async with sessionmaker() as s:  # created on API startup in real runs
        source = await SourceService(s).create(
            f"orio{secrets.token_hex(3)}", "Orio", "orio", orio_client.DEFAULT_BASE_URL
        )
        await s.commit()
    sid = str(source.id)
    listed = (await client.get(API, headers=h)).json()
    assert sid in [x["id"] for x in listed] and "token" not in json.dumps(listed)
    assert (await client.post(API, headers=h, json={"code": "x", "name": "x"})).status_code == 405

    # Refresh runs as a task; run it inline here.
    assert (await client.post(f"{API}/{sid}/refresh", headers=h)).status_code == 202
    async with sessionmaker() as s:
        svc = SourceService(s)
        result = await svc.refresh(await svc.get(uuid.UUID(sid)))
        await s.commit()
    assert result == {"vendors": 3, "with_stores": 2, "with_products": 2, "unlisted": 0}

    page = (await client.get(f"{API}/{sid}/vendors", headers=h, params={"has_products": True})).json()
    assert [v["external_id"] for v in page["items"]] == [orio.big, orio.unnamed]  # most products first
    assert page["items"][1]["name"] == "Glamish"  # empty business name -> store name
    assert page["items"][0]["product_count"] == 10 and page["items"][0]["store_count"] == 2
    found = (await client.get(f"{API}/{sid}/vendors", headers=h, params={"q": "outlet"})).json()
    assert [v["external_id"] for v in found["items"]] == [orio.big]  # search by store name too

    vid = page["items"][0]["id"]
    detail = (await client.get(f"{API}/{sid}/vendors/{vid}", headers=h, params={"live": True})).json()
    assert [s["id"] for s in detail["stores"]] == [orio.store_a, orio.store_b]
    assert not any(s["enabled"] for s in detail["stores"]) and detail["provider"] is None

    bad = await client.post(
        f"{API}/{sid}/vendors/{vid}/import", headers=h, json={"store_ids": [orio.store_c]}
    )
    assert bad.status_code == 400  # another vendor's store
    r = await client.post(
        f"{API}/{sid}/vendors/{vid}/import",
        headers=h,
        json={"store_ids": [orio.store_a], "delivery_fee": "180"},
    )
    assert r.status_code == 201, r.text
    pid, job_id = uuid.UUID(r.json()["provider_id"]), uuid.UUID(r.json()["job_id"])
    async with sessionmaker() as s:
        from app.modules.providers.models import Provider

        imported = await s.get(Provider, pid)
        assert imported is not None and imported.code.startswith("BZ-V-")
    assert any(n.endswith("run_sync_job") for n, *_ in sent_tasks)
    again = await client.post(f"{API}/{sid}/vendors/{vid}/import", headers=h, json={"store_ids": []})
    assert again.status_code == 409

    async with sessionmaker() as s:  # the token is not copied into the vendor's config
        cfg = decrypt_json((await ProviderRepository(s).get_config(pid)).encrypted_config)  # type: ignore[union-attr]
    assert not cfg.get("token")
    assert cfg["acno"] == orio.big and [x["id"] for x in cfg["stores"]] == [orio.store_a]

    await SyncEngine(sessionmaker).run(job_id)
    stats = await Normalizer(sessionmaker).run(pid)
    products = await _products_for(sessionmaker, pid)
    assert len(products) == 7 and stats is not None
    titles = {p.title for p in products}
    assert all(t.startswith("Oud Perfume") for t in titles)

    # Enable the second store too -> 10 products; then only store B -> store A's products go.
    r = await client.put(
        f"{API}/{sid}/vendors/{vid}/stores", headers=h, json={"store_ids": [orio.store_a, orio.store_b]}
    )
    await SyncEngine(sessionmaker).run(uuid.UUID(r.json()["job_id"]))
    await Normalizer(sessionmaker).run(pid)
    assert len(await _products_for(sessionmaker, pid)) == 10
    detail = (await client.get(f"{API}/{sid}/vendors/{vid}", headers=h)).json()
    assert all(s["enabled"] for s in detail["stores"]) and detail["provider"]["delivery_fee"] == "180.00"

    r = await client.put(f"{API}/{sid}/vendors/{vid}/stores", headers=h, json={"store_ids": [orio.store_b]})
    await SyncEngine(sessionmaker).run(uuid.UUID(r.json()["job_id"]))
    await Normalizer(sessionmaker).run(pid)
    async with sessionmaker() as s:
        from app.modules.catalog.models import ProductOffer

        active = list(
            await s.scalars(
                select(ProductOffer).where(ProductOffer.provider_id == pid, ProductOffer.is_active)
            )
        )
    assert len(active) == 3

    # Token rotation: Orio starts expecting a new token -> sync fails cleanly; after the new
    # token is set in .env (here: settings) every imported vendor uses it.
    orio.token = "mkp_rotated_token_999"
    r = await client.post(f"{API}/{sid}/vendors/{vid}/sync", headers=h)
    async with sessionmaker() as s:
        status = await SyncEngine(sessionmaker).run(uuid.UUID(r.json()["job_id"]))
        job = await s.get(ProviderSyncJob, uuid.UUID(r.json()["job_id"]))
    assert (
        status.value == "failed" and job is not None and "unauthorized" in (job.error_message or "").lower()
    )
    monkeypatch.setattr(get_settings(), "orio_api_token", SecretStr("mkp_rotated_token_999"))
    r = await client.post(f"{API}/{sid}/vendors/{vid}/sync", headers=h)
    assert (await SyncEngine(sessionmaker).run(uuid.UUID(r.json()["job_id"]))).value == "succeeded"

    imported = (await client.get(f"{API}/{sid}/vendors", headers=h, params={"imported": True})).json()
    assert [v["external_id"] for v in imported["items"]] == [orio.big]
    async with sessionmaker() as s:
        sv = await s.scalar(select(SourceVendor).where(SourceVendor.external_id == orio.big))
    assert sv is not None and sv.provider_id == pid
