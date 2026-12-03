"""Order fulfilment tasks (queue: sync - vendor API calls live with the other vendor traffic)."""

import asyncio
import uuid
from typing import Any

import redis

from app.core.config import get_settings
from app.core.db import worker_sessionmaker
from app.modules.orders.fulfilment import FulfilmentService
from app.modules.providers import adapters as _adapters  # noqa: F401 - registers adapters
from app.workers.celery_app import celery_app

PREFIX = "app.modules.orders.tasks."
SUBMIT_TASK = PREFIX + "submit_vendor_order"


def _run(fn: Any) -> Any:
    async def _inner() -> Any:
        sm, engine = worker_sessionmaker()
        try:
            async with sm() as s:
                result = await fn(s)
                await s.commit()
                return result
        finally:
            await engine.dispose()

    return asyncio.run(_inner())


@celery_app.task(name=SUBMIT_TASK, bind=True, max_retries=None, acks_late=True)  # type: ignore[untyped-decorator]
def submit_vendor_order(self: Any, vendor_order_id: str) -> str:
    # One submitter per vendor order at a time (double dispatch must never double-submit).
    r = redis.Redis.from_url(str(get_settings().redis_url))
    lock = r.lock(f"orders:submit:{vendor_order_id}", timeout=300, blocking=False)
    if not lock.acquire():
        return "locked"
    try:
        outcome = _run(lambda s: FulfilmentService(s).submit(uuid.UUID(vendor_order_id)))
    finally:
        lock.release()
    if outcome.retry:
        attempt = self.request.retries
        raise self.retry(countdown=min(30 * 2**attempt, 1800))  # 30s, 1m, 2m, 4m ... (max 30m)
    return str(outcome.state.value)


@celery_app.task(name=PREFIX + "sync_vendor_orders")  # type: ignore[untyped-decorator]
def sync_vendor_orders() -> dict[str, int]:
    """Poll vendor statuses; also re-dispatch submissions whose task was lost."""

    async def _go(s: Any) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
        svc = FulfilmentService(s)
        return await svc.due_for_sync(), await svc.stuck_submissions()

    due, stuck = _run(_go)
    for vid in due:
        _run(lambda s, vid=vid: FulfilmentService(s).sync(vid))
    for vid in stuck:
        dispatch_submit(vid)
    return {"synced": len(due), "redispatched": len(stuck)}


def dispatch_submit(vendor_order_id: uuid.UUID) -> None:
    """Call after the order is committed."""
    celery_app.send_task(SUBMIT_TASK, args=[str(vendor_order_id)])
