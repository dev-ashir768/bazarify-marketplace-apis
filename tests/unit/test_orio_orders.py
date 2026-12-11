"""Orio create_order: payload mapping and how each kind of reply becomes a vendor-order outcome."""

import json
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import get_settings
from app.modules.providers.adapters.base import AdapterContext
from app.modules.providers.adapters.orio import cities
from app.modules.providers.adapters.orio.adapter import OrioAdapter, pick_location
from app.modules.providers.normalized import StockStatus
from app.modules.providers.order_contract import (
    OrderCustomer,
    OrderLine,
    VendorOrderError,
    VendorOrderRequest,
    VendorOrderState,
)

ACNO = "OR-00101"


@pytest.fixture(autouse=True)
def orio_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    s = get_settings()
    monkeypatch.setattr(s, "orio_api_token", SecretStr("tok_123456789"))
    monkeypatch.setattr(s, "orio_orders_enabled", True)
    monkeypatch.setattr(s, "orio_city_ids", {})
    monkeypatch.setattr(s, "orio_cities_token", SecretStr("city_tok_1234"))
    monkeypatch.setattr(cities, "default_transport", httpx.MockTransport(fake_cities))
    cities.clear_cache()


CITY_CALLS: list[dict[str, Any]] = []


def fake_cities(r: httpx.Request) -> httpx.Response:
    assert r.headers["authorization"] == "Bearer city_tok_1234"
    CITY_CALLS.append(json.loads(r.content))
    rows = [
        {"id": 655, "country_id": 1, "city_name": "Karachi"},
        {"id": 791, "country_id": 1, "city_name": " Lahore "},
        {"id": 20, "country_id": 1, "city_name": "Alipur"},
        {"id": 21, "country_id": 1, "city_name": "alipur"},
    ]
    return httpx.Response(200, json=rows)


def _loc(loc: int, qty: int | None, default: bool = False) -> dict[str, Any]:
    return {"location_id": loc, "name": "L", "quantity": qty, "is_default": default}


def _req(
    city: str = "karachi ",
    phone: str = "+923001234567",
    product: str = "145",
    variant: str = "",
    locations: list[dict[str, Any]] | None = None,
) -> VendorOrderRequest:
    locs = [_loc(12, -1, True)] if locations is None else locations
    return VendorOrderRequest(
        reference="VO-1001",
        customer=OrderCustomer(
            name="Ali Raza", phone=phone, email=None, address_line="House 12, Street 4",
            city=city, area="Clifton", postal_code=None, notes="Call first",
        ),
        lines=[OrderLine(product, variant, "SKU-1", "Oud 50ml", 2, Decimal("1500.00"), locs)],
        currency="PKR", items_total=Decimal("3000.00"), delivery_fee=Decimal("200.00"),
        cod_amount=Decimal("3200.00"),
    )  # fmt: skip


class FakeOrio:
    """Only create_order exists here: placing an order must call nothing else."""

    def __init__(self, create: httpx.Response | None = None) -> None:
        self.create = create or _reply(
            "1", {"status": "1", "order_id": 78451, "message": "Order Created", "errors": []}
        )
        self.orders: list[dict[str, Any]] = []

    def __call__(self, r: httpx.Request) -> httpx.Response:
        assert r.headers["authorization"] == "Bearer tok_123456789"
        assert r.url.path.endswith("/create_order"), r.url.path
        self.orders.append(json.loads(r.content))
        return self.create


def _adapter(handler: Any) -> OrioAdapter:
    return OrioAdapter(
        AdapterContext(base_url=None, config={"acno": ACNO}), transport=httpx.MockTransport(handler)
    )


def _reply(status: str, row: dict[str, Any] | None) -> httpx.Response:
    payload: Any = {"summary": {}, "orders": [row]} if row else []
    return httpx.Response(200, json={"status": status, "message": "m", "payload": payload})


async def test_created_payload() -> None:
    fake = FakeOrio()
    a = _adapter(fake)
    res = await a.place_order(_req(product="592959", variant="31352", locations=[_loc(3582, 12, True)]))
    await a.aclose()
    assert res.external_order_id == "78451" and res.state == VendorOrderState.SUBMITTED
    assert fake.orders == [{"orders": [{
        "acno": ACNO, "order_ref": "VO-1001", "payment_method_id": 1, "destination_city_id": 655,
        "city_name": "karachi ", "consignee_name": "Ali Raza", "consignee_contact": "+923001234567",
        "consignee_address": "House 12, Street 4, Clifton", "consignee_email": None, "remarks": "Call first",
        "shipping_charges": 200.0,
        "line_items": [{"product_id": 592959, "variation_id": 31352, "location_id": 3582, "quantity": 2}],
    }]}]  # fmt: skip


@pytest.mark.parametrize(
    ("locations", "expected"),
    [
        ([_loc(3582, 12, True), _loc(3692, 6)], 3582),  # default has stock
        ([_loc(3582, 1, True), _loc(3692, 6)], 3692),  # default short -> one with stock
        ([_loc(3582, 0, True), _loc(3692, 1)], 3582),  # nobody has enough -> default
        ([_loc(5121, -1, True)], 5121),  # not tracked
    ],
)
def test_location(locations: list[dict[str, Any]], expected: int) -> None:
    assert _adapter(FakeOrio()).resolve_line(_req(locations=locations).lines[0])["location_id"] == expected


@pytest.mark.parametrize(
    ("req", "needle"),
    [
        (_req(phone="+447700900123"), "Pakistani mobile"),
        (_req(product="abc"), "Not an Orio product"),
        (_req(locations=[]), "no warehouse location"),
    ],
)
async def test_permanent_errors(req: VendorOrderRequest, needle: str) -> None:
    fake = FakeOrio()
    a = _adapter(fake)
    with pytest.raises(VendorOrderError) as e:
        await a.place_order(req)
    await a.aclose()
    assert needle in str(e.value) and not e.value.retryable and not fake.orders


def test_pick_location() -> None:
    assert pick_location([], 1) is None


async def test_cities(monkeypatch: pytest.MonkeyPatch) -> None:
    a = _adapter(lambda r: None)
    CITY_CALLS.clear()
    assert await a.resolve_city("karachi ") == 655 and await a.resolve_city("LAHORE") == 791
    assert CITY_CALLS == [{"acno": "OR-00009", "user_id": 38, "country_id": 1}]  # fetched once, cached
    with pytest.raises(VendorOrderError) as e:
        await a.resolve_city("Alipur")  # listed twice: ambiguous
    assert "ORIO_CITY_IDS" in str(e.value) and not e.value.retryable
    monkeypatch.setattr(get_settings(), "orio_city_ids", {"Alipur": 20})
    assert await a.resolve_city("alipur") == 20

    cities.clear_cache()
    monkeypatch.setattr(
        cities, "default_transport", httpx.MockTransport(lambda r: httpx.Response(401, json={}))
    )
    with pytest.raises(VendorOrderError) as e:
        await a.resolve_city("Karachi")
    assert e.value.retryable  # nothing was sent to Orio yet


@pytest.mark.parametrize(
    ("response", "retryable", "needle"),
    [
        (_reply("0", {"status": "0", "order_id": None, "message": "Validation Error for order_ref VO-1001",
                      "errors": ["consignee_address: too short"]}), False, "too short"),
        (_reply("0", {"status": "0", "order_id": None,
                      "message": "Failed to communicate with order processing service", "errors": []}),
         True, "Failed"),
        (_reply("0", None), False, "create_order"),  # request rejected (token etc.)
        (httpx.Response(502, text="bad gateway"), False, "Check Orio OMS"),  # outcome unknown
        (httpx.Response(200, text="<html>"), False, "Check Orio OMS"),
    ],
)  # fmt: skip
async def test_create_failures(response: httpx.Response, retryable: bool, needle: str) -> None:
    fake = FakeOrio(response)
    a = _adapter(fake)
    with pytest.raises(VendorOrderError) as e:
        await a.place_order(_req())
    await a.aclose()
    assert e.value.retryable is retryable and needle in str(e.value)
    assert len(fake.orders) == 1  # never resent automatically: a resend could duplicate the order


def test_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    assert OrioAdapter.can_order()
    monkeypatch.setattr(get_settings(), "orio_orders_enabled", False)
    assert not OrioAdapter.can_order()


VARIABLE = {
    "id": 592959, "acno": "OR-00009", "product_name": "Testing Microstore variable", "price": "2100.00",
    "sale_price": "0.00", "compare_at_price": "0.00", "inventory_policy": "1", "on_sale": "N",
    "image": "dummy.jpg", "product_weight": "0.50", "sku_code": "SKU-89898-v1", "type": "variable",
    "description": "&lt;p&gt;Soft &amp;amp; light&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Cotton&lt;/li&gt;&lt;/ul&gt;",
    "inventory": [],
    "variations": [
        {"variation_id": 31351, "sku_code": "SKU-89898-v1", "price": 2100, "sale_price": 0, "weight": "0.50",
         "inventory_policy": "0", "attribute_values": ["Small"], "attribute_label": "Small",
         "inventory": [{"location_id": 3582, "location_name": "DFQQ", "quantity": 16, "default": 1}]},
        {"variation_id": 31352, "sku_code": "SKU-89898-v2", "price": 2200, "sale_price": 0, "weight": "0.50",
         "inventory_policy": "0", "attribute_values": ["Medium"], "attribute_label": "Medium",
         "inventory": [{"location_id": 3582, "location_name": "DFQQ", "quantity": 12, "default": 1},
                       {"location_id": 3692, "location_name": "Flat", "quantity": 6, "default": 0}]},
        {"variation_id": 31353, "sku_code": "SKU-89898-v3", "price": 2300, "sale_price": 0, "weight": "0.50",
         "inventory_policy": "0", "attribute_values": ["Large"], "attribute_label": "Large", "inventory": []},
    ],
}  # fmt: skip


def test_normalize_variations() -> None:
    p = _adapter(FakeOrio()).normalize("592959", VARIABLE)
    assert p.description == "Soft & light\nCotton"
    small, medium, large = p.variants
    assert (medium.external_variant_id, medium.sku, medium.price) == (
        "31352",
        "SKU-89898-v2",
        Decimal("2200"),
    )
    assert medium.options == {"Variant": "Medium"} and medium.stock_quantity == 18
    assert [(loc.location_id, loc.quantity, loc.is_default) for loc in medium.locations] == [
        (3582, 12, True),
        (3692, 6, False),
    ]
    assert small.stock_quantity == 16 and small.stock_status == StockStatus.IN_STOCK
    assert large.stock_status == StockStatus.OUT_OF_STOCK and not large.locations  # nowhere to ship from


def test_normalize_simple_stock() -> None:
    a = _adapter(FakeOrio())
    base = {"id": 1, "product_name": "Mug", "price": "500.00", "sale_price": "0.00", "variations": []}
    untracked = a.normalize("1", {**base, "inventory_policy": "0", "inventory": [
        {"location_id": 5121, "location_name": "Default", "quantity": -1, "default": 1}]})  # fmt: skip
    v = untracked.variants[0]
    assert v.external_variant_id == "" and v.stock_status == StockStatus.IN_STOCK and v.stock_quantity is None
    assert v.locations[0].location_id == 5121
    empty = a.normalize("1", {**base, "inventory_policy": "0", "inventory": [
        {"location_id": 9, "quantity": 0, "default": 1}]})  # fmt: skip
    assert empty.variants[0].stock_status == StockStatus.OUT_OF_STOCK
    keep_selling = a.normalize("1", {**base, "inventory_policy": "1", "inventory": [
        {"location_id": 9, "quantity": 0, "default": 1}]})  # fmt: skip
    assert keep_selling.variants[0].stock_status == StockStatus.IN_STOCK


async def test_checkout_city_names(monkeypatch: pytest.MonkeyPatch) -> None:
    names = await cities.names()
    assert "Karachi" in names and "Lahore" in names
    assert "Alipur" not in names  # ambiguous: can't be delivered to until mapped
    assert names == sorted(names, key=str.lower)
    monkeypatch.setattr(get_settings(), "orio_city_ids", {"alipur": 20})
    assert "Alipur" in await cities.names()
