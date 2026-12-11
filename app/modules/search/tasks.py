"""Search indexing tasks (queue: `search`)."""

import asyncio
import uuid
from dataclasses import asdict
from typing import Any

from app.core.db import worker_sessionmaker
from app.modules.ranking.engine import RankingEngine
from app.modules.search.client import new_client
from app.modules.search.indexer import index_products, reindex_all
from app.workers.celery_app import celery_app
from app.workers.dispatch import flush_flag_key, pending_key, reindex_lock_key, sync_redis

PREFIX = "app.modules.search.tasks."
FLUSH_BATCH = 500


def _run(fn: Any) -> Any:
    async def _inner() -> Any:
        sm, engine = worker_sessionmaker()
        client = new_client()
        try:
            async with sm() as s:
                return await fn(s, client)
        finally:
            await client.close()
            await engine.dispose()

    return asyncio.run(_inner())


@celery_app.task(  # type: ignore[untyped-decorator]
    name=PREFIX + "index_products", autoretry_for=(Exception,), retry_backoff=True, max_retries=5
)
def index_products_task(product_ids: list[str]) -> dict[str, int]:
    async def _go(s: Any, client: Any) -> dict[str, int]:
        ids = [uuid.UUID(p) for p in product_ids]
        await RankingEngine(s).compute(ids)  # fresh score for changed products (price, rating, ...)
        await s.commit()
        return asdict(await index_products(s, client, ids))

    result: dict[str, int] = _run(_go)
    return result


@celery_app.task(name=PREFIX + "flush_pending_index")  # type: ignore[untyped-decorator]
def flush_pending_index() -> int:
    """Index every product queued via enqueue_search_index, in bulk batches."""
    r = sync_redis()
    r.delete(flush_flag_key())  # anything queued from now on schedules a new flush
    total = 0
    while True:
        ids = r.spop(pending_key(), FLUSH_BATCH)
        if not ids:
            return total
        try:
            index_products_task.run(list(ids))  # in-process: one ranking + bulk index per batch
        except Exception:
            r.sadd(pending_key(), *ids)  # nothing is lost: retried by the next flush
            raise
        total += len(ids)


@celery_app.task(name=PREFIX + "reindex_all")  # type: ignore[untyped-decorator]
def reindex_all_task() -> dict[str, Any]:
    async def _go(s: Any, client: Any) -> dict[str, Any]:
        return await reindex_all(s, client)

    try:
        result: dict[str, Any] = _run(_go)
    finally:
        sync_redis().delete(reindex_lock_key())
    return result
