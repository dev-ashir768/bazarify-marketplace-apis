"""Orio OMS marketplace API (https://oms.getorio.com/api/marketplace).

    GET  /brands                      -> every vendor: {acno, business_name}
    POST /getbranddetail.php {acno[]} -> stores: {customer_platform_id, acno, store, website_name,
                                                   shipment_count, product_count}
    POST /getproducts.php {acno[], customer_platform_id[], limit, offset} -> products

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
    def __init__(self, message: str, *, auth: bool = False) -> None:
        super().__init__(message)
        self.auth = auth  # bad/expired token: retrying won't help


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

    async def aclose(self) -> None:
        await self.http.aclose()
