import uuid

from httpx import AsyncClient

API = "/api/v1"


async def test_health_and_ready(client: AsyncClient) -> None:
    assert (await client.get("/health")).json() == {"status": "ok"}
    assert (await client.get("/ready")).json()["database"] == "up"


async def test_register_login_refresh_profile(client: AsyncClient) -> None:
    email = f"user-{uuid.uuid4().hex[:8]}@example.com"
    creds = {"email": email, "password": "correct-horse-battery"}

    r = await client.post(f"{API}/auth/register", json={**creds, "full_name": "Test User"})
    assert r.status_code == 201, r.text
    assert r.json()["roles"] == ["customer"]

    dup = await client.post(f"{API}/auth/register", json=creds)
    assert dup.status_code == 409

    bad = await client.post(f"{API}/auth/login", json={**creds, "password": "wrong-password"})
    assert bad.status_code == 401

    tokens = (await client.post(f"{API}/auth/login", json=creds)).json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    profile = await client.get(f"{API}/users/profile", headers=headers)
    assert profile.json()["email"] == email

    upd = await client.patch(f"{API}/users/profile", headers=headers, json={"full_name": "Renamed"})
    assert upd.json()["full_name"] == "Renamed"

    refreshed = await client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refreshed.status_code == 200

    # access token must not work as a refresh token
    wrong = await client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["access_token"]})
    assert wrong.status_code == 401


async def test_profile_requires_auth(client: AsyncClient) -> None:
    assert (await client.get(f"{API}/users/profile")).status_code == 401
