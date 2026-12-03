"""Vendor directory refresh (queue: sync). ~6k vendors: 1 brands call + ~13 detail calls."""

import asyncio
import uuid
from typing import Any

from sqlalchemy import select

from app.core.db import worker_sessionmaker
from app.core.logging import get_logger
from app.modules.sources.models import VendorSource
from app.modules.sources.service import SourceService
from app.workers.celery_app import celery_app

REFRESH_TASK = "app.modules.sources.tasks.refresh_source"
log = get_logger(__name__)


async def _refresh(source_id: uuid.UUID) -> dict[str, Any]:
    sm, engine = worker_sessionmaker()
    try:
        async with sm() as s:
            svc = SourceService(s)
            source = await svc.get(source_id)
            try:
                result = await svc.refresh(source)
            except Exception as exc:
                await s.commit()  # keep last_refresh_error
                log.error("source_refresh_failed", source=str(source_id), error=str(exc)[:300])
                return {"error": str(exc)[:300]}
            await s.commit()
            return result
    finally:
        await engine.dispose()


@celery_app.task(name=REFRESH_TASK, soft_time_limit=900)  # type: ignore[untyped-decorator]
def refresh_source(source_id: str) -> dict[str, Any]:
    return asyncio.run(_refresh(uuid.UUID(source_id)))


@celery_app.task(name="app.modules.sources.tasks.refresh_all")  # type: ignore[untyped-decorator]
def refresh_all() -> int:
    async def _ids() -> list[uuid.UUID]:
        sm, engine = worker_sessionmaker()
        try:
            async with sm() as s:
                return list(await s.scalars(select(VendorSource.id).where(VendorSource.is_active)))
        finally:
            await engine.dispose()

    ids = asyncio.run(_ids())
    for sid in ids:
        refresh_source.delay(str(sid))
    return len(ids)
