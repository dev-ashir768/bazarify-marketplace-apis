from typing import Any

import pytest
from httpx import AsyncClient

from app.core.config import get_settings
from app.modules.system import health


def test_disk_thresholds(monkeypatch: pytest.MonkeyPatch) -> None:
    disks = health.disk_usage()
    assert disks and all(0 <= d.used_pct <= 100 for d in disks)
    monkeypatch.setattr(get_settings(), "disk_warn_pct", 0.001)
    monkeypatch.setattr(get_settings(), "disk_critical_pct", 0.002)
    assert health.check_disk() and all(d.status == "critical" for d in health.disk_usage())


async def test_system_health_endpoint(
    client: AsyncClient, admin_headers: dict[str, str], sessionmaker: Any
) -> None:
    r = await client.get("/api/v1/admin/system/health", headers=admin_headers)
    assert r.status_code == 200
    body = r.json()
    assert {"status", "version", "disk", "database", "redis", "search", "jobs"} <= body.keys()
    assert body["database"]["size_bytes"] > 0 and body["database"]["largest_tables"]
    assert set(body["redis"]["queue_lengths"]) == {"default", "sync", "images", "search"}

    customer = {"email": "health-customer@example.com", "password": "customer-pass-1"}
    await client.post("/api/v1/auth/register", json=customer)
    token = (await client.post("/api/v1/auth/login", json=customer)).json()["access_token"]
    denied = await client.get("/api/v1/admin/system/health", headers={"Authorization": f"Bearer {token}"})
    assert denied.status_code == 403
