"""Cross-module task dispatch by name, so modules don't import each other's task code.

Call only after the related DB changes are committed (workers read from the database).

Search indexing is batched and debounced: product ids go into a Redis set and one flush task
runs DEBOUNCE_S later, indexing everything that accumulated (e.g. 97 image updates for a sync
become one bulk request instead of 97 jobs). Without Redis it falls back to direct dispatch.
"""

import uuid
from collections.abc import Iterable
from functools import lru_cache

import redis

from app.core.config import get_settings
from app.core.logging import get_logger
from app.workers.celery_app import celery_app

log = get_logger(__name__)

INDEX_PRODUCTS_TASK = "app.modules.search.tasks.index_products"
FLUSH_INDEX_TASK = "app.modules.search.tasks.flush_pending_index"
CHUNK = 200
DEBOUNCE_S = 5


def pending_key() -> str:
    return f"{get_settings().opensearch_index_prefix}:search:pending"


def reindex_lock_key() -> str:
    """Set while a full rebuild runs, so only one runs at a time (TTL guards a crashed worker)."""
    return f"{get_settings().opensearch_index_prefix}:search:reindex"


REINDEX_LOCK_TTL = 3600


def flush_flag_key() -> str:
    return f"{get_settings().opensearch_index_prefix}:search:flush-scheduled"


@lru_cache
def sync_redis() -> "redis.Redis":
    return redis.Redis.from_url(str(get_settings().redis_url), decode_responses=True, socket_timeout=2)


def enqueue_search_index(product_ids: Iterable[uuid.UUID | str]) -> None:
    ids = list(dict.fromkeys(str(p) for p in product_ids))
    if not ids:
        return
    try:
        r = sync_redis()
        r.sadd(pending_key(), *ids)
        if r.set(flush_flag_key(), "1", nx=True, ex=DEBOUNCE_S * 6):
            celery_app.send_task(FLUSH_INDEX_TASK, countdown=DEBOUNCE_S)
        return
    except redis.RedisError:
        log.warning("search_batching_unavailable_direct_dispatch", count=len(ids))
    for i in range(0, len(ids), CHUNK):
        celery_app.send_task(INDEX_PRODUCTS_TASK, args=[ids[i : i + CHUNK]])
