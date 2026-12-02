import httpx
import pytest

from app.modules.providers.adapters.http import ProviderHttpClient, ProviderHttpError


def _client(handler: httpx.MockTransport, attempts: int = 3) -> ProviderHttpClient:
    return ProviderHttpClient(
        "https://provider.test",
        transport=handler,
        max_attempts=attempts,
        backoff_base=0.001,
        backoff_max=0.01,
    )


async def test_retries_429_then_succeeds() -> None:
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"ok": True})

    client = _client(httpx.MockTransport(handler))
    assert await client.get_json("/products") == {"ok": True}
    assert len(calls) == 2
    await client.aclose()


async def test_gives_up_after_max_attempts_on_5xx() -> None:
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(503)

    client = _client(httpx.MockTransport(handler), attempts=3)
    with pytest.raises(ProviderHttpError) as exc:
        await client.get_json("/products")
    assert exc.value.status_code == 503
    assert len(calls) == 3
    await client.aclose()


async def test_does_not_retry_client_errors() -> None:
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(401)

    client = _client(httpx.MockTransport(handler))
    with pytest.raises(ProviderHttpError):
        await client.get_json("/products")
    assert len(calls) == 1
    await client.aclose()


async def test_retries_timeouts() -> None:
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if len(calls) < 3:
            raise httpx.ReadTimeout("slow", request=req)
        return httpx.Response(200, json=[])

    client = _client(httpx.MockTransport(handler))
    assert await client.get_json("/products") == []
    await client.aclose()
