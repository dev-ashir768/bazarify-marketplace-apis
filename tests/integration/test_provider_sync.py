import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.core.exceptions import ConflictError
from app.modules.providers.adapters.base import ProductPage
from app.modules.providers.adapters.mock.adapter import MockAdapter
from app.modules.providers.models import ProviderRawProduct, SyncStatus, SyncTrigger, SyncType
from app.modules.providers.repository import ProviderRepository
from app.modules.providers.schemas import ProviderCreate
from app.modules.providers.service import ProviderService
from app.modules.providers.sync_engine import SyncEngine

API = "/api/v1/admin"


async def _provider(sm: Any, **config: Any) -> uuid.UUID:
    async with sm() as s:
        svc = ProviderService(ProviderRepository(s))
        p = await svc.create(
            ProviderCreate(code=f"mock_{uuid.uuid4().hex[:8]}", name="Mock", adapter_key="mock")
        )
        await svc.set_credentials(p.id, config)
        await s.commit()
        return p.id


async def _sync(sm: Any, provider_id: uuid.UUID, sync_type: SyncType) -> Any:
    async with sm() as s:
        job = await ProviderService(ProviderRepository(s)).start_job(
            provider_id, sync_type, SyncTrigger.MANUAL
        )
        await s.commit()
    status = await SyncEngine(sm).run(job.id)
    async with sm() as s:
        return status, await ProviderRepository(s).get_job(job.id)


async def _present_count(sm: Any, provider_id: uuid.UUID) -> int:
    async with sm() as s:
        return await s.scalar(
            select(func.count()).where(
                ProviderRawProduct.provider_id == provider_id, ProviderRawProduct.is_present.is_(True)
            )
        )  # type: ignore[return-value]


async def test_full_incremental_and_removal_lifecycle(sessionmaker: Any) -> None:
    pid = await _provider(sessionmaker, product_count=25, page_size=10)

    status, job = await _sync(sessionmaker, pid, SyncType.FULL)
    assert status == SyncStatus.SUCCEEDED
    assert (job.items_seen, job.items_created, job.items_updated) == (25, 25, 0)
    assert await _present_count(sessionmaker, pid) == 25

    # Same data again -> idempotent, everything unchanged.
    _, job = await _sync(sessionmaker, pid, SyncType.FULL)
    assert (job.items_created, job.items_updated, job.items_unchanged) == (0, 0, 25)

    # Incremental with no provider changes -> nothing fetched.
    _, job = await _sync(sessionmaker, pid, SyncType.INCREMENTAL)
    assert job.sync_type == SyncType.INCREMENTAL and job.items_seen == 0

    # Provider changes prices -> incremental picks them up as updates.
    async with sessionmaker() as s:
        await ProviderService(ProviderRepository(s)).set_credentials(
            pid, {"product_count": 25, "page_size": 10, "revision": 2}
        )
        await s.commit()
    _, job = await _sync(sessionmaker, pid, SyncType.INCREMENTAL)
    assert job.items_updated == 25

    # Provider drops 5 products -> full sync marks them absent.
    async with sessionmaker() as s:
        await ProviderService(ProviderRepository(s)).set_credentials(
            pid, {"product_count": 20, "page_size": 10, "revision": 2}
        )
        await s.commit()
    _, job = await _sync(sessionmaker, pid, SyncType.FULL)
    assert job.items_removed == 5
    assert await _present_count(sessionmaker, pid) == 20


async def test_only_one_active_job_per_provider(sessionmaker: Any) -> None:
    pid = await _provider(sessionmaker)
    async with sessionmaker() as s:
        svc = ProviderService(ProviderRepository(s))
        await svc.start_job(pid, SyncType.FULL, SyncTrigger.MANUAL)
        with pytest.raises(ConflictError):
            await svc.start_job(pid, SyncType.FULL, SyncTrigger.MANUAL)


async def test_adapter_failure_marks_job_failed(sessionmaker: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    pid = await _provider(sessionmaker)

    async def boom(self: MockAdapter, *, cursor: str | None = None) -> AsyncIterator[ProductPage]:
        raise RuntimeError("provider exploded")
        yield  # pragma: no cover

    monkeypatch.setattr(MockAdapter, "iter_products", boom)
    status, job = await _sync(sessionmaker, pid, SyncType.FULL)
    assert status == SyncStatus.FAILED
    assert "provider exploded" in job.error_message
    async with sessionmaker() as s:
        logs, _ = await ProviderRepository(s).list_logs(job_id=job.id, level="error", limit=10, offset=0)
        assert logs


async def test_admin_api_requires_permission(client: AsyncClient) -> None:
    creds = {"email": f"c-{uuid.uuid4().hex[:8]}@example.com", "password": "customer-pass-1"}
    await client.post("/api/v1/auth/register", json=creds)
    token = (await client.post("/api/v1/auth/login", json=creds)).json()["access_token"]
    r = await client.get(f"{API}/providers", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403


async def test_admin_provider_flow(
    client: AsyncClient, admin_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatched: list[uuid.UUID] = []
    monkeypatch.setattr("app.modules.providers.tasks.dispatch_sync_job", dispatched.append)

    code = f"acme_{uuid.uuid4().hex[:6]}"
    r = await client.post(
        f"{API}/providers", headers=admin_headers, json={"code": code, "name": "Acme", "adapter_key": "mock"}
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert r.json()["has_credentials"] is False

    bad_adapter = await client.post(
        f"{API}/providers", headers=admin_headers, json={"code": "x_bad", "name": "X", "adapter_key": "nope"}
    )
    assert bad_adapter.status_code == 422

    bad_cfg = await client.put(
        f"{API}/providers/{pid}/credentials", headers=admin_headers, json={"config": {"page_size": 0}}
    )
    assert bad_cfg.status_code == 400

    ok_cfg = await client.put(
        f"{API}/providers/{pid}/credentials", headers=admin_headers, json={"config": {"product_count": 5}}
    )
    assert ok_cfg.status_code == 204
    detail = (await client.get(f"{API}/providers/{pid}", headers=admin_headers)).json()
    assert detail["has_credentials"] is True
    assert "config" not in detail

    sync = await client.post(f"{API}/providers/{pid}/sync", headers=admin_headers, json={"sync_type": "full"})
    assert sync.status_code == 202
    assert dispatched == [uuid.UUID(sync.json()["id"])]

    again = await client.post(f"{API}/providers/{pid}/sync", headers=admin_headers, json={})
    assert again.status_code == 409

    jobs = (await client.get(f"{API}/sync-jobs", params={"provider_id": pid}, headers=admin_headers)).json()
    assert jobs["total"] == 1 and jobs["items"][0]["status"] == "pending"
