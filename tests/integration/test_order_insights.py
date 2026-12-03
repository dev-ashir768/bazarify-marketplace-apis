"""Vendor-side outcomes kept for the future: API log (masked), cancel reasons, customer history
per phone, vendor performance."""

import json
import secrets
import uuid
from typing import Any

from httpx import AsyncClient

from app.modules.orders.fulfilment import FulfilmentService
from app.modules.orders.vendor_log import redact
from tests.integration.test_orders import _variant, _vendor

API = "/api/v1"


def _phone() -> str:
    return "0345" + "".join(secrets.choice("0123456789") for _ in range(7))


async def _order(client: AsyncClient, variant: str, phone: str, name: str = "Bilal Ahmed") -> dict[str, Any]:
    customer = {"name": name, "phone": phone, "email": "bilal@example.com",
                "address_line": "House 9, Street 4", "city": "Karachi"}  # fmt: skip
    r = await client.post(
        f"{API}/checkout/orders",
        json={"items": [{"variant_id": variant, "quantity": 1}], "customer": customer},
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )
    assert r.status_code == 201, r.text
    return dict(r.json())


async def _run(sm: Any, sent_tasks: list[Any], syncs: int) -> None:
    """Submit every queued vendor order, then sync it `syncs` times."""
    ids = [uuid.UUID(a[0]) for n, a, _ in sent_tasks if n.endswith("submit_vendor_order")]
    sent_tasks.clear()
    async with sm() as s:
        svc = FulfilmentService(s)
        for vid in ids:
            await svc.submit(vid)
            for _ in range(syncs):
                await svc.sync(vid)
        await s.commit()


def test_redaction() -> None:
    out = redact(
        {
            "customer": {
                "name": "Ali Raza",
                "phone": "+923001234567",
                "email": "a@b.com",
                "address_line": "H1",
            },
            "lines": [{"title": "Watch", "unit_price": "150.00"}],
            "reference": "BZ-1",
            "message": "call 0300 1234567 or mail ali@x.pk",
            "cod_amount": 150,
        }
    )
    blob = json.dumps(out)
    assert "Ali" not in blob and "1234567" not in blob and "a@b.com" not in blob and "ali@x.pk" not in blob
    assert out["customer"]["phone"] == "***567" and out["lines"][0]["title"] == "Watch"
    assert out["reference"] == "BZ-1" and out["cod_amount"] == 150


async def test_fake_order_rejected_by_vendor(
    client: AsyncClient, sessionmaker: Any, sent_tasks: list[Any], admin_headers: dict[str, str]
) -> None:
    vendor, _ = await _vendor(sessionmaker, 5_000_000 + secrets.randbelow(10_000) * 10, "100",
                              order_mode="reject_fake")  # fmt: skip
    variant, _, _ = await _variant(sessionmaker, vendor)
    phone = _phone()
    placed = await _order(client, variant, phone)
    await _run(sessionmaker, sent_tasks, syncs=1)

    orders = (
        await client.get(f"{API}/admin/orders", headers=admin_headers, params={"q": placed["number"]})
    ).json()
    detail = (
        await client.get(f"{API}/admin/orders/{orders['items'][0]['id']}", headers=admin_headers)
    ).json()
    part = detail["admin_parts"][0]
    assert part["state"] == "cancelled" and part["cancel_reason"] == "fake_order"
    assert part["vendor_status"] == "Fake Order - Verification Failed"
    assert part["closed_at"] and part["confirmed_at"] is None
    assert detail["status"] == "cancelled"
    assert any(h["note"] == "vendor: Fake Order - Verification Failed" for h in detail["history"])
    hist = detail["customer_history"]
    assert hist["orders"] == 1 and hist["cancel_reasons"] == {"fake_order": 1}
    assert "flagged_fake_by_vendor" in hist["flags"]

    logs = (
        await client.get(f"{API}/admin/vendor-orders/{part['id']}/api-logs", headers=admin_headers)
    ).json()
    assert [entry["operation"] for entry in logs] == ["place", "get"] and all(e["success"] for e in logs)
    sent = logs[0]["request"]
    assert sent["reference"] == part["number"] and sent["customer"]["phone"].startswith("***")
    assert "Bilal" not in json.dumps(logs) and "bilal@example.com" not in json.dumps(logs)
    assert logs[1]["response"]["cancel_reason"] == "fake_order"


async def test_customer_history_and_vendor_performance(
    client: AsyncClient, sessionmaker: Any, sent_tasks: list[Any], admin_headers: dict[str, str]
) -> None:
    seed = 5_100_000 + secrets.randbelow(10_000) * 10
    good, _ = await _vendor(sessionmaker, seed, "100")  # accepts, auto-progresses to delivered
    refuse, _ = await _vendor(sessionmaker, seed + 3, "100", order_mode="refuse_delivery")
    down, _ = await _vendor(sessionmaker, seed + 6, "100", order_mode="fail_permanent")
    v_good, v_refuse, v_down = [(await _variant(sessionmaker, v))[0] for v in (good, refuse, down)]
    phone = _phone()

    for _ in range(2):
        await _order(client, v_good, phone)
    for _ in range(2):
        await _order(client, v_refuse, phone)
    await _order(client, v_down, phone)
    await _run(sessionmaker, sent_tasks, syncs=4)  # submitted -> confirmed -> shipped -> delivered/returned

    h = (await client.get(f"{API}/admin/customers/history", headers=admin_headers,
                          params={"phone": phone.replace("0345", "+92345")})).json()  # fmt: skip
    assert (h["orders"], h["delivered"], h["returned"], h["failed"]) == (5, 2, 2, 1)
    assert h["delivery_rate"] == 0.5 and h["cancel_reasons"] == {"customer_refused": 2}
    assert "often_refuses_delivery" in h["flags"] and "flagged_fake_by_vendor" not in h["flags"]
    assert float(h["cod_collected"]) > 0

    perf = (
        await client.get(f"{API}/admin/vendors/performance", headers=admin_headers, params={"days": 1})
    ).json()
    by_id = {v["provider_id"]: v for v in perf["vendors"]}
    g, r, d = by_id[str(good)], by_id[str(refuse)], by_id[str(down)]
    assert (g["delivered"], g["delivery_rate"], g["acceptance_rate"]) == (2, 1.0, 1.0)
    assert g["avg_minutes_to_confirm"] is not None and g["avg_hours_to_deliver"] is not None
    assert (r["returned"], r["return_rate"], r["cancel_reasons"]) == (2, 1.0, {"customer_refused": 2})
    assert (d["failed"], d["acceptance_rate"], d["api_error_rate"]) == (1, 0.0, 1.0)
    assert g["api_calls"] >= 2 and g["api_error_rate"] == 0.0 and g["api_avg_ms"] is not None

    one = (await client.get(f"{API}/admin/vendors/performance", headers=admin_headers,
                            params={"provider_id": str(good)})).json()  # fmt: skip
    assert [v["provider_id"] for v in one["vendors"]] == [str(good)]


async def test_admin_cancel_records_reason(
    client: AsyncClient, sessionmaker: Any, sent_tasks: list[Any], admin_headers: dict[str, str]
) -> None:
    vendor, _ = await _vendor(sessionmaker, 5_200_000 + secrets.randbelow(10_000) * 10, "100",
                              auto_progress=False)  # fmt: skip
    variant, _, _ = await _variant(sessionmaker, vendor)
    placed = await _order(client, variant, _phone())
    await _run(sessionmaker, sent_tasks, syncs=0)
    order_id = (
        await client.get(f"{API}/admin/orders", headers=admin_headers, params={"q": placed["number"]})
    ).json()["items"][0]["id"]
    part_id = (await client.get(f"{API}/admin/orders/{order_id}", headers=admin_headers)).json()[
        "admin_parts"
    ][0]["id"]
    r = await client.post(
        f"{API}/admin/vendor-orders/{part_id}/cancel",
        headers=admin_headers,
        json={"reason": "address_issue", "note": "Area not served by vendor"},
    )
    part = r.json()["admin_parts"][0]
    assert (part["state"], part["cancel_reason"], part["cancel_note"]) == (
        "cancelled",
        "address_issue",
        "Area not served by vendor",
    )
    bad = await client.post(
        f"{API}/admin/vendor-orders/{part_id}/cancel", headers=admin_headers, json={"reason": "x"}
    )
    assert bad.status_code == 422
