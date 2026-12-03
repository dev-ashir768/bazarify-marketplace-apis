"""Cross-module task dispatch by name, so modules don't import each other's task code.

Call only after the related DB changes are committed (workers read from the database).
"""

import uuid
from collections.abc import Iterable

from app.workers.celery_app import celery_app

INDEX_PRODUCTS_TASK = "app.modules.search.tasks.index_products"
CHUNK = 200


def enqueue_search_index(product_ids: Iterable[uuid.UUID | str]) -> None:
    ids = list(dict.fromkeys(str(p) for p in product_ids))
    for i in range(0, len(ids), CHUNK):
        celery_app.send_task(INDEX_PRODUCTS_TASK, args=[ids[i : i + CHUNK]])
