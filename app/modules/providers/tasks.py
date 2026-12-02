"""Celery tasks for provider sync (queue: `sync`)."""

import asyncio
import uuid

from app.core.db import worker_sessionmaker
from app.modules.providers import adapters as _adapters  # noqa: F401 - registers adapters
from app.modules.providers.models import SyncStatus
from app.modules.providers.repository import ProviderRepository
from app.modules.providers.service import ProviderService
from app.modules.providers.sync_engine import SyncEngine
from app.workers.celery_app import celery_app

NORMALIZE_TASK = "app.modules.catalog.tasks.normalize_provider"


@celery_app.task(name="app.modules.providers.tasks.run_sync_job")  # type: ignore[untyped-decorator]
def run_sync_job(job_id: str) -> str:
    async def _run() -> tuple[SyncStatus, uuid.UUID | None]:
        sm, engine = worker_sessionmaker()
        try:
            status = await SyncEngine(sm).run(uuid.UUID(job_id))
            async with sm() as s:
                job = await ProviderRepository(s).get_job(uuid.UUID(job_id))
                return status, job.provider_id if job else None
        finally:
            await engine.dispose()

    status, provider_id = asyncio.run(_run())
    if status == SyncStatus.SUCCEEDED and provider_id:
        # Referenced by name so the providers module doesn't import the catalog module.
        celery_app.send_task(NORMALIZE_TASK, args=[str(provider_id)])
    return status.value


@celery_app.task(name="app.modules.providers.tasks.schedule_due_syncs")  # type: ignore[untyped-decorator]
def schedule_due_syncs() -> int:
    async def _run() -> list[uuid.UUID]:
        sm, engine = worker_sessionmaker()
        try:
            async with sm() as s:
                jobs = await ProviderService(ProviderRepository(s)).due_jobs()
                await s.commit()
                return [j.id for j in jobs]
        finally:
            await engine.dispose()

    job_ids = asyncio.run(_run())
    for jid in job_ids:
        dispatch_sync_job(jid)
    return len(job_ids)


def dispatch_sync_job(job_id: uuid.UUID) -> None:
    """Hand a committed job to a worker. Call only after the job row is committed."""
    run_sync_job.delay(str(job_id))
