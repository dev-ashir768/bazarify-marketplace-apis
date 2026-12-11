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


def _inv(loc: int, qty: int, default: int = 0) -> dict[str, Any]:
    return {"id": loc * 10, "location_id": loc, "quantity": qty, "default": default, "location_name": "L"}


DETAILS: dict[int, dict[str, Any]] = {
    145: {"id": 145, "default_inventory": [_inv(12, -1, 1)], "variations": []},
    300: {
        "id": 300,
        "default_inventory": [_inv(7, 50, 1)],
        "variations": [
            {"variation_id": 901, "sku_code": "SKU-A", "inventory": [_inv(7, 5, 1)]},
            {"variation_id": 902, "sku_code": "SKU-B", "inventory": [_inv(7, 0, 1), _inv(8, 9)]},
        ],
    },
    400: {
        "id": 400,
        "default_inventory": [_inv(3, 1, 1)],
        "variations": [{"variation_id": 77, "inventory": []}],
    },
}


def _req(
    city: str = "karachi ",
    phone: str = "+923001234567",
    product: str = "145",
    variant: str = "",
    sku: str = "SKU-1",
) -> VendorOrderRequest:
    return VendorOrderRequest(
        reference="VO-1001",
        customer=OrderCustomer(
            name="Ali Raza", phone=phone, email=None, address_line="House 12, Street 4",
            city=city, area="Clifton", postal_code=None, notes="Call first",
        ),
        lines=[OrderLine(product, variant, sku, "Oud 50ml", 2, Decimal("1500.00"))],
        currency="PKR", items_total=Decimal("3000.00"), delivery_fee=Decimal("200.00"),
        cod_amount=Decimal("3200.00"),
    )  # fmt: skip


class FakeOrio:
    """productdetail.php from DETAILS; create_order answers with `create`."""

    def __init__(self, create: httpx.Response | None = None) -> None:
        self.create = create or _reply(
            "1", {"status": "1", "order_id": 78451, "message": "Order Created", "errors": []}
        )
        self.orders: list[dict[str, Any]] = []

    def __call__(self, r: httpx.Request) -> httpx.Response:
        assert r.headers["authorization"] == "Bearer tok_123456789"
        body = json.loads(r.content)
        if r.url.path.endswith("/productdetail.php"):
            assert body["acno"] == ACNO
            d = DETAILS.get(body["product_id"])
            if d is None:
                return httpx.Response(200, json={"status": 0, "message": "Product not found", "payload": []})
            return httpx.Response(200, json={"status": 1, "message": "Success", "payload": d})
        assert r.url.path.endswith("/create_order")
        self.orders.append(body)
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
    res = await a.place_order(_req())
    await a.aclose()
    assert res.external_order_id == "78451" and res.state == VendorOrderState.SUBMITTED
    assert fake.orders == [{"orders": [{
        "acno": ACNO, "order_ref": "VO-1001", "payment_method_id": 1, "destination_city_id": 655,
        "city_name": "karachi ", "consignee_name": "Ali Raza", "consignee_contact": "+923001234567",
        "consignee_address": "House 12, Street 4, Clifton", "consignee_email": None, "remarks": "Call first",
        "shipping_charges": 200.0,
        "line_items": [{"product_id": 145, "variation_id": 0, "location_id": 12, "quantity": 2}],
    }]}]  # fmt: skip


@pytest.mark.parametrize(
    ("product", "variant", "sku", "expected"),
    [
        ("300", "", "SKU-A", (901, 7)),  # variation by SKU, default location has stock
        ("300", "", "SKU-B", (902, 8)),  # default location empty -> the one with stock
        ("300", "902", "", (902, 8)),  # variation by our variant id
        ("400", "", "X", (77, 3)),  # single variation; falls back to the product's inventory
    ],
)
async def test_variation_and_location(
    product: str, variant: str, sku: str, expected: tuple[int, int]
) -> None:
    a = _adapter(FakeOrio())
    line = await a.resolve_line(_req(product=product, variant=variant, sku=sku).lines[0])
    await a.aclose()
    assert (line["variation_id"], line["location_id"]) == expected


@pytest.mark.parametrize(
    ("req", "needle"),
    [
        (_req(phone="+447700900123"), "Pakistani mobile"),
        (_req(product="abc"), "Not an Orio product id"),
        (_req(product="300", sku="SKU-Z"), "can't tell which"),
        (_req(product="999"), "Product not found"),
    ],
)
async def test_permanent_errors(req: VendorOrderRequest, needle: str) -> None:
    fake = FakeOrio()
    a = _adapter(fake)
    with pytest.raises(VendorOrderError) as e:
        await a.place_order(req)
    await a.aclose()
    assert needle in str(e.value) and not e.value.retryable and not fake.orders


async def test_detail_outage_is_retryable() -> None:
    a = _adapter(lambda r: httpx.Response(503))
    with pytest.raises(VendorOrderError) as e:
        await a.resolve_line(_req().lines[0])
    await a.aclose()
    assert e.value.retryable


def test_pick_location() -> None:
    assert pick_location([], 1) is None
    assert pick_location([_inv(1, 0), _inv(2, 0, 1)], 3) == 2  # nobody has stock: default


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
