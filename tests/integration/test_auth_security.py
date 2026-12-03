"""Refresh-token rotation/reuse detection, logout, and request rate limits."""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from app.core.config import get_settings
from app.core.redis import get_redis
from app.modules.users import service as user_service
from app.modules.users.models import RefreshToken

API = "/api/v1/auth"


async def _account(client: AsyncClient) -> dict[str, str]:
    creds = {"email": f"sec-{uuid.uuid4().hex[:8]}@example.com", "password": "security-pass-1"}
    assert (await client.post(f"{API}/register", json=creds)).status_code == 201
    return creds


async def _login(client: AsyncClient, creds: dict[str, str]) -> dict[str, str]:
    r = await client.post(f"{API}/login", json=creds)
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


async def _refresh(client: AsyncClient, token: str) -> Any:
    return await client.post(f"{API}/refresh", json={"refresh_token": token})


async def test_rotation_and_reuse_detection(sessionmaker: Any, client: AsyncClient) -> None:
    creds = await _account(client)
    first = await _login(client, creds)

    second = (await _refresh(client, first["refresh_token"])).json()
    assert second["refresh_token"] != first["refresh_token"]

    # Immediate re-use of the old token (two tabs racing): rejected, session survives.
    assert (await _refresh(client, first["refresh_token"])).status_code == 401
    third = (await _refresh(client, second["refresh_token"])).json()
    assert "refresh_token" in third

    # Old token replayed later = theft: the whole session (family) is revoked.
    async with sessionmaker() as s:
        await s.execute(
            update(RefreshToken)
            .where(RefreshToken.revoked_reason == "rotated")
            .values(revoked_at=RefreshToken.revoked_at - user_service.ROTATION_GRACE * 2)
        )
        await s.commit()
    assert (await _refresh(client, first["refresh_token"])).status_code == 401
    assert (await _refresh(client, third["refresh_token"])).status_code == 401  # legit holder logged out too


async def test_logout_and_logout_all(client: AsyncClient) -> None:
    creds = await _account(client)
    phone, laptop = await _login(client, creds), await _login(client, creds)

    assert (
        await client.post(f"{API}/logout", json={"refresh_token": phone["refresh_token"]})
    ).status_code == 204
    assert (await _refresh(client, phone["refresh_token"])).status_code == 401
    assert (await _refresh(client, laptop["refresh_token"])).status_code == 200  # other session unaffected
    # Idempotent and silent for junk tokens.
    assert (await client.post(f"{API}/logout", json={"refresh_token": "garbage"})).status_code == 204

    tablet = await _login(client, creds)
    headers = {"Authorization": f"Bearer {tablet['access_token']}"}
    assert (await client.post(f"{API}/logout-all", headers=headers)).status_code == 204
    assert (await _refresh(client, tablet["refresh_token"])).status_code == 401


async def test_unknown_email_costs_a_password_check(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real = user_service.burn_password_check
    monkeypatch.setattr(user_service, "burn_password_check", lambda p: (calls.append(p), real(p)))
    r = await client.post(f"{API}/login", json={"email": "nobody-here@example.com", "password": "whatever-1"})
    assert r.status_code == 401 and calls == ["whatever-1"]


@pytest.fixture
async def limits_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "rate_limits_enabled", True)
    r = get_redis()
    async for key in r.scan_iter("rl:auth:*"):  # fresh windows for this test
        await r.delete(key)


async def test_login_limited_per_account(client: AsyncClient, limits_on: None) -> None:
    creds = {"email": f"brute-{uuid.uuid4().hex[:8]}@example.com", "password": "wrong-password-1"}
    codes = [(await client.post(f"{API}/login", json=creds)).status_code for _ in range(11)]
    assert codes[:10] == [401] * 10
    last = await client.post(f"{API}/login", json=creds)
    assert last.status_code == 429 and int(last.headers["retry-after"]) > 0
    assert last.json()["error"]["code"] == "rate_limited"


async def test_register_limited_per_ip(client: AsyncClient, limits_on: None) -> None:
    statuses = []
    for _ in range(11):
        creds = {"email": f"bulk-{uuid.uuid4().hex[:8]}@example.com", "password": "bulk-password-1"}
        statuses.append((await client.post(f"{API}/register", json=creds)).status_code)
    assert statuses[:10] == [201] * 10 and statuses[10] == 429


async def test_change_password_signs_out_other_sessions(client: AsyncClient) -> None:
    creds = await _account(client)
    phone, laptop = await _login(client, creds), await _login(client, creds)
    h = {"Authorization": f"Bearer {laptop['access_token']}"}

    wrong = await client.post(
        "/api/v1/users/password",
        headers=h,
        json={"current_password": "nope", "new_password": "brand-new-pass-1"},
    )
    assert wrong.status_code == 401
    same = await client.post(
        "/api/v1/users/password",
        headers=h,
        json={"current_password": creds["password"], "new_password": creds["password"]},
    )
    assert same.status_code == 409

    r = await client.post(
        "/api/v1/users/password",
        headers=h,
        json={"current_password": creds["password"], "new_password": "brand-new-pass-1"},
    )
    assert r.status_code == 200 and r.json()["refresh_token"]
    assert (await _refresh(client, phone["refresh_token"])).status_code == 401  # other device signed out
    assert (await _refresh(client, laptop["refresh_token"])).status_code == 401  # old token too
    assert (await _refresh(client, r.json()["refresh_token"])).status_code == 200  # this device continues
    assert (await client.post(f"{API}/login", json=creds)).status_code == 401
    assert (
        await client.post(f"{API}/login", json={**creds, "password": "brand-new-pass-1"})
    ).status_code == 200
