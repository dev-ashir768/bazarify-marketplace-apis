"""COD checkout: quotes, guest/user orders, vendor submission, status sync, failures, admin."""

import secrets
import uuid
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.modules.catalog.models import ProductOffer, ProductVariant
from app.modules.orders.fulfilment import MAX_ATTEMPTS, FulfilmentService
from app.modules.orders.models import Order, OrderStatus, PaymentStatus, VendorOrder
from app.modules.providers.adapters.mock.adapter import MockAdapter
from app.modules.providers.adapters.registry import _REGISTRY, register_adapter
from app.modules.providers.order_contract import VendorOrderState
from app.modules.providers.repository import ProviderRepository
from app.modules.providers.schemas import ProviderCreate
from app.modules.providers.service import ProviderService
from app.modules.providers.sync_engine import build_adapter
from app.modules.tracking.models import EventType, ProductEvent
from tests.integration.test_catalog import _sync_and_normalize

API = "/api/v1"

if "mock_no_orders" not in _REGISTRY:

    @register_adapter("mock_no_orders")
    class _NoOrders(MockAdapter):
        supports_orders = False


async def _vendor(sm: Any, seed: int, fee: str, adapter: str = "mock", **cfg: Any) -> tuple[uuid.UUID, str]:
    prefix = f"V{uuid.uuid4().hex[:8]}"  # unique: mock vendor orders live in Redis across runs
    async with sm() as s:
        svc = ProviderService(ProviderRepository(s))
        p = await svc.create(
            ProviderCreate(
                code=f"v_{prefix.lower()}",
                name=f"Vendor {prefix}",
                adapter_key=adapter,
                delivery_fee=Decimal(fee),
            )
        )
        await svc.set_credentials(
            p.id, {"product_count": 2, "catalog_seed": seed, "id_prefix": prefix, **cfg}
        )
        await s.commit()
    await _sync_and_normalize(sm, p.id)
    return p.id, prefix


async def _variant(sm: Any, provider_id: uuid.UUID, single: bool = True) -> tuple[str, Decimal, int]:
    """(variant id, price, stock) of one of the vendor's offers (single-variant product if possible)."""
    async with sm() as s:
        row = (
            await s.execute(
                select(ProductOffer.variant_id, ProductOffer.price, ProductOffer.stock_quantity)
                .join(ProductVariant, ProductVariant.id == ProductOffer.variant_id)
                .where(ProductOffer.provider_id == provider_id, ProductOffer.stock_quantity > 2)
                .order_by(ProductVariant.options == {} if single else ProductVariant.id)
                .limit(1)
            )
        ).one()
    return str(row[0]), row[1], row[2]


CUSTOMER = {
    "name": "Ayesha  Khan",
    "phone": "0300-1234567",
    "address_line": "House 12, Street 5, Block B",
    "city": "Lahore",
    "area": "Gulberg",
}


async def _place(
    client: AsyncClient, items: list[dict[str, Any]], key: str | None = None, **extra: Any
) -> Any:
    return await client.post(
        f"{API}/checkout/orders",
        json={"items": items, "customer": CUSTOMER, **extra},
        headers={"Idempotency-Key": key or uuid.uuid4().hex, **extra.pop("headers", {})},
    )


@pytest.fixture
async def two_vendors(sessionmaker: Any) -> dict[str, Any]:
    # Fresh seeds per test: identical seeds would (correctly) merge products across test vendors.
    base = 2_000_000 + secrets.randbelow(100_000) * 10
    a, _ = await _vendor(sessionmaker, base, "150")
    b, _ = await _vendor(sessionmaker, base + 5, "200")
    va, price_a, stock_a = await _variant(sessionmaker, a)
    vb, price_b, _ = await _variant(sessionmaker, b)
    return {"a": a, "b": b, "va": va, "vb": vb, "price_a": price_a, "price_b": price_b, "stock_a": stock_a}


async def test_quote_splits_by_vendor(client: AsyncClient, two_vendors: dict[str, Any]) -> None:
    v = two_vendors
    q = await client.post(
        f"{API}/checkout/quote",
        json={"items": [{"variant_id": v["va"], "quantity": 2}, {"variant_id": v["vb"], "quantity": 1},
                        {"variant_id": str(uuid.uuid4()), "quantity": 1},
                        {"variant_id": v["va"], "quantity": 0}]},
    )  # fmt: skip
    assert q.status_code == 422  # quantity 0 rejected

    q = (
        await client.post(
            f"{API}/checkout/quote",
            json={
                "items": [
                    {"variant_id": v["va"], "quantity": 2},
                    {"variant_id": v["vb"], "quantity": 1},
                    {"variant_id": str(uuid.uuid4()), "quantity": 1},
                ]
            },
        )
    ).json()
    fees = sorted(Decimal(g["delivery_fee"]) for g in q["groups"])
    assert fees == [Decimal("150"), Decimal("200")]
    assert Decimal(q["items_total"]) == v["price_a"] * 2 + v["price_b"]
    assert Decimal(q["grand_total"]) == Decimal(q["items_total"]) + Decimal("350")
    assert [p["reason"] for p in q["problems"]] == ["unavailable"]

    too_many = (
        await client.post(f"{API}/checkout/quote", json={"items": [{"variant_id": v["va"], "quantity": 20}]})
    ).json()
    if v["stock_a"] < 20:
        assert too_many["problems"][0]["reason"] == "insufficient_stock"


async def test_guest_order_end_to_end(
    client: AsyncClient, sessionmaker: Any, two_vendors: dict[str, Any], sent_tasks: list[Any]
) -> None:
    v = two_vendors
    items = [{"variant_id": v["va"], "quantity": 2}, {"variant_id": v["vb"], "quantity": 1}]
    total = (await client.post(f"{API}/checkout/quote", json={"items": items})).json()["grand_total"]

    key = uuid.uuid4().hex
    r = await _place(client, items, key=key, expected_total=total)
    assert r.status_code == 201, r.text
    order = r.json()
    assert order["status"] == "placed" and order["payment_method"] == "cod"
    assert order["customer_phone"] == "+923001234567" and order["customer_name"] == "Ayesha Khan"
    assert [p["number"] for p in order["parts"]] == [f"{order['number']}-1", f"{order['number']}-2"]
    assert order["tracking_token"] and Decimal(order["grand_total"]) == Decimal(total)
    submits = [a[0] for n, a, _ in sent_tasks if n.endswith("submit_vendor_order")]
    assert len(submits) == 2  # no confirmation step: both parts dispatched immediately

    # Retried request (same key) returns the same order, not a second one.
    again = await _place(client, items, key=key, expected_total=total)
    assert again.json()["number"] == order["number"] and again.json()["tracking_token"] is None

    async with sessionmaker() as s:
        offer = await s.scalar(
            select(ProductOffer).where(
                ProductOffer.variant_id == uuid.UUID(v["va"]), ProductOffer.provider_id == v["a"]
            )
        )
        assert offer.stock_quantity == v["stock_a"] - 2  # reserved locally until the next vendor sync
        purchases = await s.scalar(
            select(func.count()).where(
                ProductEvent.event_type == EventType.PURCHASE,
                ProductEvent.context["order"].astext == order["number"],
            )
        )
        assert purchases == 2

        # Vendor lifecycle: submit -> confirmed -> shipped (tracking) -> delivered (COD collected).
        svc = FulfilmentService(s)
        for vid in submits:
            assert (await svc.submit(uuid.UUID(vid))).state == VendorOrderState.SUBMITTED
        await s.commit()
        db_order = await s.scalar(select(Order).where(Order.number == order["number"]))
        assert db_order.status == OrderStatus.PROCESSING
        first = uuid.UUID(submits[0])
        for expected in ("confirmed", "shipped", "delivered"):
            assert (await svc.sync(first)).value == expected
        await s.commit()
        vo = await s.get(VendorOrder, first)
        assert vo.payment_status == PaymentStatus.COD_COLLECTED and vo.tracking_number
        assert (
            await s.get(Order, db_order.id, populate_existing=True)
        ).status == OrderStatus.PARTIALLY_DELIVERED

    # Guest tracking: secret link, or number + phone (any common format). Wrong secret -> 404.
    track = await client.get(
        f"{API}/orders/track", params={"number": order["number"], "token": order["tracking_token"]}
    )
    assert track.status_code == 200 and track.json()["status"] == "partially_delivered"
    by_phone = await client.get(
        f"{API}/orders/track", params={"number": order["number"], "phone": "+92 300 1234567"}
    )
    assert by_phone.status_code == 200
    assert (
        await client.get(f"{API}/orders/track", params={"number": order["number"], "token": "nope"})
    ).status_code == 404
    assert (
        await client.get(f"{API}/orders/track", params={"number": order["number"], "phone": "03009999999"})
    ).status_code == 404


async def test_price_change_and_bad_requests(client: AsyncClient, two_vendors: dict[str, Any]) -> None:
    items = [{"variant_id": two_vendors["va"], "quantity": 1}]
    r = await _place(client, items, expected_total="1.00")
    assert (
        r.status_code == 409 and r.json()["error"]["code"] == "quote_changed" and r.json()["quote"]["groups"]
    )
    no_key = await client.post(f"{API}/checkout/orders", json={"items": items, "customer": CUSTOMER})
    assert no_key.status_code == 422
    bad_phone = await client.post(
        f"{API}/checkout/orders",
        json={"items": items, "customer": {**CUSTOMER, "phone": "12"}},
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )
    assert bad_phone.status_code == 422


async def test_vendor_failures_retry_and_no_duplicates(
    client: AsyncClient, sessionmaker: Any, admin_headers: dict[str, str], sent_tasks: list[Any]
) -> None:
    flaky, _ = await _vendor(sessionmaker, 982_001, "100", order_mode="fail_transient")
    variant, _, _ = await _variant(sessionmaker, flaky)
    order = (await _place(client, [{"variant_id": variant, "quantity": 1}])).json()
    vid = uuid.UUID([a[0] for n, a, _ in sent_tasks if n.endswith("submit_vendor_order")][-1])

    async with sessionmaker() as s:
        svc = FulfilmentService(s)
        outcomes = [await svc.submit(vid) for _ in range(MAX_ATTEMPTS)]
        await s.commit()
    assert all(o.retry for o in outcomes[:-1]) and outcomes[-1].state == VendorOrderState.FAILED
    detail = (
        await client.get(f"{API}/admin/orders", headers=admin_headers, params={"q": order["number"]})
    ).json()
    assert detail["items"][0]["status"] == "action_required"

    # Vendor fixed -> admin retries -> succeeds.
    async with sessionmaker() as s:
        await ProviderService(ProviderRepository(s)).set_credentials(
            flaky, {"product_count": 2, "catalog_seed": 982_001, "id_prefix": "FIXED" + uuid.uuid4().hex[:6]}
        )
        await s.commit()
    r = await client.post(f"{API}/admin/vendor-orders/{vid}/retry", headers=admin_headers)
    assert r.status_code == 200 and r.json()["admin_parts"][0]["state"] == "pending_submission"
    async with sessionmaker() as s:
        assert (await FulfilmentService(s).submit(vid)).state == VendorOrderState.SUBMITTED
        await s.commit()

    # Unknown outcome (timeout after the vendor already created it): the retry must NOT duplicate.
    ok, prefix = await _vendor(sessionmaker, 983_001, "100")
    variant2, _, _ = await _variant(sessionmaker, ok)
    await _place(client, [{"variant_id": variant2, "quantity": 1}])
    vid2 = uuid.UUID([a[0] for n, a, _ in sent_tasks if n.endswith("submit_vendor_order")][-1])
    async with sessionmaker() as s:
        vo = await s.get(VendorOrder, vid2)
        provider = await ProviderRepository(s).get(ok)
        adapter = await build_adapter(s, provider)
        req = await FulfilmentService(s)._request(vo, await s.get(Order, vo.order_id))
        first = await adapter.place_order(req)  # the "lost" first attempt
        vo.submit_attempts = 1
        await s.commit()
        result = await FulfilmentService(s).submit(vid2)
        await s.commit()
        assert result.state == VendorOrderState.SUBMITTED
        assert (await s.get(VendorOrder, vid2)).external_order_id == first.external_order_id
        stored = await adapter._r.hgetall(adapter._key())
        await adapter.aclose()
    assert len([k for k in stored if not k.startswith(prefix + "-ORD")]) == 1  # one order at the vendor

    # Permanent rejection: fails at once, no retries.
    bad, _ = await _vendor(sessionmaker, 984_001, "100", order_mode="fail_permanent")
    variant3, _, _ = await _variant(sessionmaker, bad)
    await _place(client, [{"variant_id": variant3, "quantity": 1}])
    vid3 = uuid.UUID([a[0] for n, a, _ in sent_tasks if n.endswith("submit_vendor_order")][-1])
    async with sessionmaker() as s:
        out = await FulfilmentService(s).submit(vid3)
        await s.commit()
    assert out.state == VendorOrderState.FAILED and not out.retry


async def test_not_orderable_vendor(client: AsyncClient, sessionmaker: Any) -> None:
    p, _ = await _vendor(sessionmaker, 985_001, "0", adapter="mock_no_orders")
    variant, _, _ = await _variant(sessionmaker, p)
    q = (
        await client.post(f"{API}/checkout/quote", json={"items": [{"variant_id": variant, "quantity": 1}]})
    ).json()
    assert q["problems"][0]["reason"] == "not_orderable"


async def test_admin_actions_user_history_and_verified_review(
    client: AsyncClient, sessionmaker: Any, admin_headers: dict[str, str], sent_tasks: list[Any]
) -> None:
    vendor, _ = await _vendor(sessionmaker, 986_001, "120")
    variant, _, _ = await _variant(sessionmaker, vendor)
    creds = {"email": f"buyer-{uuid.uuid4().hex[:6]}@example.com", "password": "buyer-pass-123"}
    await client.post(f"{API}/auth/register", json=creds)
    token = (await client.post(f"{API}/auth/login", json=creds)).json()["access_token"]
    user = {"Authorization": f"Bearer {token}"}

    placed = (await _place(client, [{"variant_id": variant, "quantity": 1}], headers=user)).json()
    assert placed["tracking_token"] is None  # logged-in: history instead of a token
    history = (await client.get(f"{API}/users/orders", headers=user)).json()
    assert [o["number"] for o in history] == [placed["number"]]
    assert (await client.get(f"{API}/users/orders/{placed['number']}", headers=user)).status_code == 200

    vid = [a[0] for n, a, _ in sent_tasks if n.endswith("submit_vendor_order")][-1]
    async with sessionmaker() as s:
        await FulfilmentService(s).submit(uuid.UUID(vid))
        await s.commit()
    # Manual updates (vendor without status API): shipped with tracking, then delivered.
    r = await client.post(
        f"{API}/admin/vendor-orders/{vid}/state",
        headers=admin_headers,
        json={"state": "shipped", "tracking_number": "LEO123", "note": "called vendor"},
    )
    assert r.status_code == 200 and r.json()["admin_parts"][0]["tracking_number"] == "LEO123"
    await client.post(
        f"{API}/admin/vendor-orders/{vid}/state", headers=admin_headers, json={"state": "delivered"}
    )
    cancel = await client.post(f"{API}/admin/vendor-orders/{vid}/cancel", headers=admin_headers, json={})
    assert cancel.status_code == 409  # already delivered

    product_id = placed["parts"][0]["items"][0]["product_id"]
    review = await client.post(
        f"{API}/products/{product_id}/reviews",
        headers=user,
        json={"rating": 5, "body": "Arrived quickly, works well."},
    )
    assert review.status_code == 201 and review.json()["verified_purchase"] is True

    customer_admin = await client.get(f"{API}/admin/orders", headers=user)
    assert customer_admin.status_code == 403
    overview = (await client.get(f"{API}/admin/analytics", headers=admin_headers)).json()
    assert overview["orders_24h"] >= 1


async def test_admin_cancel_before_shipping(
    client: AsyncClient, sessionmaker: Any, admin_headers: dict[str, str], sent_tasks: list[Any]
) -> None:
    vendor, _ = await _vendor(sessionmaker, 987_001, "90")
    variant, _, _ = await _variant(sessionmaker, vendor)
    order = (await _place(client, [{"variant_id": variant, "quantity": 1}])).json()
    vid = [a[0] for n, a, _ in sent_tasks if n.endswith("submit_vendor_order")][-1]
    async with sessionmaker() as s:
        await FulfilmentService(s).submit(uuid.UUID(vid))
        await s.commit()
    r = await client.post(
        f"{API}/admin/vendor-orders/{vid}/cancel", headers=admin_headers, json={"note": "customer called"}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "cancelled" and body["admin_parts"][0]["payment_status"] == "not_collected"
    assert any(h["to_state"] == "cancelled" for h in body["history"])
    track = await client.get(
        f"{API}/orders/track", params={"number": order["number"], "token": order["tracking_token"]}
    )
    assert track.json()["status"] == "cancelled"
