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

PREFIX = "app.modules.search.tasks."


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


@celery_app.task(name=PREFIX + "reindex_all")  # type: ignore[untyped-decorator]
def reindex_all_task() -> dict[str, Any]:
    async def _go(s: Any, client: Any) -> dict[str, Any]:
        return await reindex_all(s, client)

    result: dict[str, Any] = _run(_go)
    return result
