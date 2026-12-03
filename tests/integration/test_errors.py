"""Every error has the same shape, carries a request id, and never echoes input or internals."""

from typing import Any

import httpx
from fastapi import APIRouter

from app.main import create_app

API = "/api/v1"


async def _client() -> tuple[httpx.AsyncClient, Any]:
    app = create_app()
    boom = APIRouter()

    @boom.get("/__boom")
    async def _boom() -> None:
        raise RuntimeError("db password=hunter2 leaked?")

    app.include_router(boom)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test"), app


def _shape(r: httpx.Response, status: int, code: str) -> dict[str, Any]:
    assert r.status_code == status, r.text
    err = r.json()["error"]
    assert err["code"] == code and err["message"]
    assert err["request_id"] and err["request_id"] == r.headers["x-request-id"]
    return dict(err)


async def test_error_shapes() -> None:
    client, _ = await _client()
    async with client as c:
        err = _shape(
            await c.post(f"{API}/auth/login", json={"email": "not-an-email", "password": "hunter2-secret"}),
            422,
            "validation_error",
        )
        assert {"field": "email", "location": "body"}.items() <= err["fields"][0].items()
        assert "hunter2" not in str(err) and "not-an-email" not in str(err)  # input not echoed

        bad_json = await c.post(
            f"{API}/auth/login", content=b"{oops", headers={"content-type": "application/json"}
        )
        assert _shape(bad_json, 422, "validation_error")["message"] == "Request body is not valid JSON"

        q = _shape(await c.get(f"{API}/products", params={"limit": 0}), 422, "validation_error")
        assert q["fields"][0]["field"] == "limit" and q["fields"][0]["location"] == "query"

        _shape(await c.get(f"{API}/does-not-exist"), 404, "not_found")
        _shape(await c.delete(f"{API}/auth/login"), 405, "method_not_allowed")
        _shape(await c.get(f"{API}/admin/me"), 401, "unauthorized")

        crash = await c.get("/__boom", headers={"Origin": "http://localhost:3000"})
        err = _shape(crash, 500, "internal_error")
        assert "hunter2" not in crash.text and "RuntimeError" not in crash.text
        assert crash.headers["access-control-allow-origin"] == "http://localhost:3000"  # CORS kept
        assert "x-request-id" in crash.headers["access-control-expose-headers"].lower()


async def test_request_id_passthrough() -> None:
    client, _ = await _client()
    async with client as c:
        ok = await c.get("/health", headers={"X-Request-ID": "frontend-abc-123"})
        assert ok.headers["x-request-id"] == "frontend-abc-123"
        evil = await c.get("/health", headers={"X-Request-ID": "x\r\nSet-Cookie: a=b"})
        assert (
            evil.headers["x-request-id"] != "x\r\nSet-Cookie: a=b" and len(evil.headers["x-request-id"]) == 32
        )
        a, b = (
            (await c.get("/health")).headers["x-request-id"],
            (await c.get("/health")).headers["x-request-id"],
        )
        assert a != b


async def test_openapi_documents_error_shape() -> None:
    _, app = await _client()
    schema = app.openapi()
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    login = schema["paths"][f"{API}/auth/login"]["post"]["responses"]
    assert login["422"]["content"]["application/json"]["schema"]["$ref"].endswith("/ErrorResponse")
    assert "default" in login
