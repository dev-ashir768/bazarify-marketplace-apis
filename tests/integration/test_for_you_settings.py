"""For You SystemSetting load/save and admin/public gates."""

import pytest
from httpx import AsyncClient

from app.modules.recommendations.settings import (
    DEFAULTS,
    SETTINGS_KEY,
    ForYouSettingsUpdate,
    get_for_you_settings,
    set_for_you_settings,
)
from app.modules.system.models import SystemSetting

API = "/api/v1"


@pytest.mark.asyncio
async def test_get_for_you_defaults_when_missing(sessionmaker) -> None:
    async with sessionmaker() as s:
        cfg = await get_for_you_settings(s)
        assert cfg.model_dump() == DEFAULTS


@pytest.mark.asyncio
async def test_set_for_you_round_trip(sessionmaker) -> None:
    async with sessionmaker() as s:
        try:
            out = await set_for_you_settings(s, ForYouSettingsUpdate(enabled=False, default_limit=8))
            await s.commit()
            assert out.enabled is False and out.default_limit == 8
            row = await s.get(SystemSetting, SETTINGS_KEY)
            assert row is not None and row.value["enabled"] is False
            again = await get_for_you_settings(s)
            assert again.enabled is False and again.default_limit == 8
        finally:
            await set_for_you_settings(s, ForYouSettingsUpdate(**DEFAULTS))
            await s.commit()


@pytest.mark.asyncio
async def test_for_you_disabled_returns_empty(sessionmaker, client: AsyncClient) -> None:
    async with sessionmaker() as s:
        try:
            await set_for_you_settings(s, ForYouSettingsUpdate(enabled=False))
            await s.commit()
            r = (await client.get(f"{API}/recommendations")).json()
            assert r == {"kind": "disabled", "items": []}
        finally:
            await set_for_you_settings(s, ForYouSettingsUpdate(**DEFAULTS))
            await s.commit()


@pytest.mark.asyncio
async def test_admin_recommendations_includes_for_you(client: AsyncClient, admin_headers) -> None:
    r = (await client.get(f"{API}/admin/recommendations", headers=admin_headers)).json()
    assert r["for_you"] == {"enabled": True, "default_limit": 10}


@pytest.mark.asyncio
async def test_admin_put_for_you(client: AsyncClient, admin_headers, sessionmaker) -> None:
    try:
        r = await client.put(
            f"{API}/admin/recommendations/for-you",
            headers=admin_headers,
            json={"enabled": False, "default_limit": 6},
        )
        assert r.status_code == 200
        assert r.json() == {"enabled": False, "default_limit": 6}
        pub = (await client.get(f"{API}/recommendations")).json()
        assert pub["kind"] == "disabled"
        bad = await client.put(
            f"{API}/admin/recommendations/for-you",
            headers=admin_headers,
            json={"default_limit": 0},
        )
        assert bad.status_code == 422
    finally:
        async with sessionmaker() as s:
            await set_for_you_settings(s, ForYouSettingsUpdate(**DEFAULTS))
            await s.commit()


@pytest.mark.asyncio
async def test_for_you_preview_cold_start(client: AsyncClient, admin_headers, sessionmaker) -> None:
    r = await client.post(
        f"{API}/admin/recommendations/for-you/preview",
        headers=admin_headers,
        json={"owner": "preview-anon-1", "limit": 5},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "cold_start"
    assert "signals" in body
    try:
        off = await client.put(
            f"{API}/admin/recommendations/for-you",
            headers=admin_headers,
            json={"enabled": False},
        )
        assert off.status_code == 200
        disabled = await client.post(
            f"{API}/admin/recommendations/for-you/preview",
            headers=admin_headers,
            json={"owner": "preview-anon-1"},
        )
        assert disabled.status_code == 200
        assert disabled.json() == {"kind": "disabled", "items": [], "signals": {}}
    finally:
        async with sessionmaker() as s:
            await set_for_you_settings(s, ForYouSettingsUpdate(**DEFAULTS))
            await s.commit()


@pytest.mark.asyncio
async def test_for_you_uses_admin_limit(client: AsyncClient, admin_headers, sessionmaker) -> None:
    """Without ?limit the shelf size is the admin's setting; an explicit limit still wins."""
    try:
        await client.put(
            f"{API}/admin/recommendations/for-you", headers=admin_headers, json={"default_limit": 2}
        )
        sid = {"X-Session-Id": "for-you-limit-check"}
        assert len((await client.get(f"{API}/recommendations", headers=sid)).json()["items"]) <= 2
        explicit = (await client.get(f"{API}/recommendations", headers=sid, params={"limit": 1})).json()
        assert len(explicit["items"]) <= 1
    finally:
        async with sessionmaker() as s:
            await set_for_you_settings(s, ForYouSettingsUpdate(**DEFAULTS))
            await s.commit()


@pytest.mark.asyncio
async def test_for_you_preview_by_customer_email(client: AsyncClient, admin_headers) -> None:
    email = "preview-customer@example.com"
    await client.post(f"{API}/auth/register", json={"email": email, "password": "preview-pass-123"})
    r = await client.post(
        f"{API}/admin/recommendations/for-you/preview", headers=admin_headers, json={"email": email.upper()}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["customer"]["email"] == email and body["kind"] in {"cold_start", "personalized"}
    missing = await client.post(
        f"{API}/admin/recommendations/for-you/preview",
        headers=admin_headers,
        json={"email": "nobody@example.com"},
    )
    assert missing.status_code == 404
