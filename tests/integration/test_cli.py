import uuid
from typing import Any

from httpx import AsyncClient

from app.cli import create_admin


async def test_create_admin_new_and_existing_user(client: AsyncClient, sessionmaker: Any) -> None:
    email = f"cli-{uuid.uuid4().hex[:8]}@example.com"
    await create_admin(email, "cli-admin-pass-1")  # new user
    tokens = (
        await client.post("/api/v1/auth/login", json={"email": email, "password": "cli-admin-pass-1"})
    ).json()
    profile = await client.get(
        "/api/v1/users/profile", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert "super_admin" in profile.json()["roles"]

    existing = f"cli-{uuid.uuid4().hex[:8]}@example.com"
    await client.post("/api/v1/auth/register", json={"email": existing, "password": "customer-pass-1"})
    await create_admin(existing, "ignored-for-existing")  # promote; password unchanged
    tokens = (
        await client.post("/api/v1/auth/login", json={"email": existing, "password": "customer-pass-1"})
    ).json()
    profile = await client.get(
        "/api/v1/users/profile", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert sorted(profile.json()["roles"]) == ["customer", "super_admin"]
