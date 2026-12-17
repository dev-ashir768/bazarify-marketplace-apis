import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.core.config import Settings
from app.core.security_headers import SecurityHeadersMiddleware


async def _app(scope, receive, send):  # type: ignore[no-untyped-def]
    await send(
        {"type": "http.response.start", "status": 200, "headers": [(b"x-frame-options", b"SAMEORIGIN")]}
    )
    await send({"type": "http.response.body", "body": b"{}"})


@pytest.mark.parametrize("hsts", [True, False])
async def test_security_headers_added_and_existing_kept(hsts: bool) -> None:
    app = SecurityHeadersMiddleware(_app, hsts=hsts)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/x")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"].startswith("default-src 'none'")
    assert r.headers["x-frame-options"] == "SAMEORIGIN"  # a proxy's value is not overwritten
    assert ("strict-transport-security" in r.headers) is hsts


def test_production_rejects_weak_secret_key() -> None:
    base = {
        "database_url": "postgresql+asyncpg://u:p@h/db",
        "redis_url": "redis://h:6379/0",
        "app_env": "production",
    }
    for weak in ("change-me", "short", "secret" + "x" * 40):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, secret_key=weak, **base)  # type: ignore[arg-type]
    assert Settings(_env_file=None, secret_key="k" * 40, **base).app_env == "production"  # type: ignore[arg-type]
