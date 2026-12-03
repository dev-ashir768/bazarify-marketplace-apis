"""Outbox sender (queue: default). Polled every 20 s by beat; also kicked right after a commit."""

import asyncio
from typing import Any

from app.core.db import worker_sessionmaker
from app.modules.notifications.models import NotificationStatus
from app.modules.notifications.service import deliver, due
from app.workers.celery_app import celery_app

SEND_TASK = "app.modules.notifications.tasks.send_pending"


@celery_app.task(name=SEND_TASK)  # type: ignore[untyped-decorator]
def send_pending() -> dict[str, int]:
    async def _go() -> dict[str, int]:
        sm, engine = worker_sessionmaker()
        counts: dict[str, int] = {}
        try:
            async with sm() as s:
                ids = await due(s)
            for nid in ids:  # one transaction per email: a failure never blocks the others
                async with sm() as s:
                    status: Any = await deliver(s, nid)
                    await s.commit()
                key = status.value if isinstance(status, NotificationStatus) else str(status)
                counts[key] = counts.get(key, 0) + 1
        finally:
            await engine.dispose()
        return counts

    return asyncio.run(_go())


def kick() -> None:
    """Send soon instead of waiting for the next poll (call after commit)."""
    celery_app.send_task(SEND_TASK)
