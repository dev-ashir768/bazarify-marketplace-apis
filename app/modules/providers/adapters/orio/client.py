"""Orio OMS marketplace API (https://oms.getorio.com/api/marketplace).

    GET  /brands                      -> every vendor: {acno, business_name}
    POST /getbranddetail.php {acno[]} -> stores: {customer_platform_id, acno, store, website_name,
                                                   shipment_count, product_count}
    POST /getproducts.php {acno[], customer_platform_id[], limit, offset} -> products
    POST /productdetail.php {acno, product_id} -> one product (dict): default_inventory[] and
         variations[] {variation_id, sku_code, inventory[]}; inventory rows {location_id, quantity,
         default}
    POST /create_order {orders: [...]} (max 50)  -> per-order results, same order as sent:
         {status: "1"|"0", message, payload: {summary, orders: [{status, acno, order_ref,
          order_id, message, errors[]}]}}; payload [] = the whole request was rejected.

Every response is {"status": 1|0, "message": ..., "payload": [...]}; status 0 is an error even
when HTTP says 200. Auth: `Authorization: Bearer <token>`.
"""

from typing import Any

import httpx

from app.modules.providers.adapters.http import ProviderHttpClient, ProviderHttpError

DEFAULT_BASE_URL = "https://oms.getorio.com/api/marketplace"
DETAIL_BATCH = 500  # vendors per getbranddetail call (tested: fast, no limit hit)
# Tests point this at an httpx.MockTransport; None = real network.
default_transport: httpx.AsyncBaseTransport | None = None


class OrioError(Exception):
    def __init__(self, message: str, *, auth: bool = False, transient: bool = False) -> None:
        super().__init__(message)
        self.auth = auth  # bad/expired token: retrying won't help
        self.transient = transient  # network / 5xx: worth retrying


class OrioUnknownOutcome(OrioError):
    """We can't tell whether Orio created the order (timeout, 5xx, unreadable reply)."""


class OrioClient:
    def __init__(
        self, token: str, base_url: str = DEFAULT_BASE_URL, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.http = ProviderHttpClient(
            base_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=60.0,
            max_attempts=4,
            transport=transport or default_transport,
        )

    async def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        try:
            resp = await self.http.request(method, path, json=body)
        except ProviderHttpError as exc:
            if exc.status_code in (401, 403):
                raise OrioError("Orio rejected the token (unauthorized)", auth=True) from exc
            raise OrioError(str(exc)) from exc
        try:
            data = resp.json()
        except ValueError as exc:
            raise OrioError(f"{path}: response is not JSON") from exc
        if not isinstance(data, dict) or data.get("status") != 1:
            message = str(data.get("message") if isinstance(data, dict) else data)[:200]
            raise OrioError(f"{path}: {message}", auth="unauthor" in message.lower())
        payload = data.get("payload") or []
        if not isinstance(payload, list):
            raise OrioError(f"{path}: payload is not a list")
        return payload

    async def brands(self) -> list[dict[str, Any]]:
        return await self._call("GET", "brands")

    async def brand_details(self, acnos: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for i in range(0, len(acnos), DETAIL_BATCH):
            out += await self._call("POST", "getbranddetail.php", {"acno": acnos[i : i + DETAIL_BATCH]})
        return out

    async def products(self, acno: str, store_id: int, *, limit: int, offset: int) -> list[dict[str, Any]]:
        body = {"acno": [acno], "customer_platform_id": [store_id], "limit": limit, "offset": offset}
        return await self._call("POST", "getproducts.php", body)

    async def product_detail(self, acno: str, product_id: int) -> dict[str, Any]:
        """One product with its inventory locations and variations. OrioError.transient marks
        network/5xx failures (worth retrying)."""
        body = {"acno": acno, "product_id": product_id}
        try:
            resp = await self.http.request("POST", "productdetail.php", json=body)
        except ProviderHttpError as exc:
            if exc.status_code in (401, 403):
                raise OrioError("Orio rejected the token (unauthorized)", auth=True) from exc
            transient = exc.status_code is None or exc.status_code >= 500
            raise OrioError(f"productdetail {product_id}: {exc}", transient=transient) from exc
        try:
            data = resp.json()
        except ValueError as exc:
            raise OrioError(f"productdetail {product_id}: response is not JSON", transient=True) from exc
        payload = data.get("payload") if isinstance(data, dict) else None
        if not isinstance(data, dict) or data.get("status") != 1 or not isinstance(payload, dict):
            message = str(data.get("message") if isinstance(data, dict) else data)[:200]
            raise OrioError(f"productdetail {product_id}: {message}")
        return payload

    async def create_order(self, order: dict[str, Any]) -> dict[str, Any]:
        """Create one order; returns its result row ({status, order_id, message, errors}).

        Sent once, never auto-retried: Orio can't look an order up by our reference, so a resend
        after a lost reply could create a duplicate. Raises OrioUnknownOutcome in that case.
        """
        try:
            resp = await self.http.request("POST", "create_order", json={"orders": [order]}, max_attempts=1)
        except ProviderHttpError as exc:
            if exc.status_code in (401, 403):
                raise OrioError("Orio rejected the token (unauthorized)", auth=True) from exc
            if exc.status_code is not None and exc.status_code < 500:
                raise OrioError(str(exc)) from exc  # rejected outright: nothing was created
            raise OrioUnknownOutcome(str(exc)) from exc
        try:
            data = resp.json()
        except ValueError as exc:
            raise OrioUnknownOutcome("create_order: response is not JSON") from exc
        if not isinstance(data, dict):
            raise OrioUnknownOutcome("create_order: unexpected response")
        payload = data.get("payload")
        message = str(data.get("message") or "")[:300]
        if not payload:  # request-level rejection (token, JSON, limits): nothing was processed
            if message == "Api Error!":
                raise OrioUnknownOutcome("create_order: Api Error!")
            raise OrioError(
                f"create_order: {message}", auth="unauthor" in message.lower() or "token" in message.lower()
            )
        rows = payload.get("orders") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise OrioUnknownOutcome(f"create_order: no order result ({message})")
        return rows[0]

    async def aclose(self) -> None:
        await self.http.aclose()
