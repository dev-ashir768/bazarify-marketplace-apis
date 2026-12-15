"""Keeps the OpenSearch index in step with PostgreSQL.

- `index_products(ids)`: incremental upsert/delete for changed products.
- `reindex_all()`: builds a brand-new versioned index, then atomically swaps the alias
  (zero downtime), replays products changed during the rebuild, and drops old indices.
"""

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from opensearchpy import AsyncOpenSearch, NotFoundError
from opensearchpy.helpers import async_bulk
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.modules.catalog.models import Product
from app.modules.search.client import products_alias
from app.modules.search.documents import SEARCHABLE_STATUSES, build_documents
from app.modules.search.index import MAPPING_VERSION, MAPPINGS, index_body

log = get_logger(__name__)
BATCH = 500


@dataclass(slots=True)
class IndexResult:
    indexed: int = 0
    deleted: int = 0
    errors: int = 0


async def current_index(client: AsyncOpenSearch) -> str | None:
    try:
        resp = await client.indices.get_alias(name=products_alias())
    except NotFoundError:
        return None
    names = list(resp)
    return names[0] if names else None


async def _create_index(client: AsyncOpenSearch) -> str:
    name = f"{products_alias()}-v{MAPPING_VERSION}-{datetime.now(UTC):%Y%m%d%H%M%S%f}"
    await client.indices.create(index=name, body=index_body())
    return name


async def ensure_index(client: AsyncOpenSearch) -> str:
    """Create the first index + alias if missing; apply additive mapping upgrades in place.

    New fields can be added to a live index. Changing an existing field's type can't, and
    needs `reindex_all` (new index + alias swap).
    """
    name = await current_index(client)
    if name:
        mapping = (await client.indices.get_mapping(index=name))[name]["mappings"]
        version = int(mapping.get("_meta", {}).get("mapping_version", 0))
        if version < MAPPING_VERSION:
            await client.indices.put_mapping(index=name, body=MAPPINGS)  # raises if not additive
            log.info("search_mapping_upgraded", index=name, from_version=version, to_version=MAPPING_VERSION)
        return name
    name = await _create_index(client)
    await client.indices.put_alias(index=name, name=products_alias())
    log.info("search_index_created", index=name)
    return name


async def _bulk(
    client: AsyncOpenSearch,
    index: str,
    docs: list[dict[str, Any]],
    remove: Sequence[uuid.UUID],
    refresh: bool,
) -> IndexResult:
    actions: list[dict[str, Any]] = [
        {"_op_type": "index", "_index": index, "_id": d["id"], "_source": d} for d in docs
    ]
    actions += [{"_op_type": "delete", "_index": index, "_id": str(pid)} for pid in remove]
    if not actions:
        return IndexResult()
    _, result = await async_bulk(client, actions, raise_on_error=False, refresh=refresh)
    errors: list[dict[str, Any]] = result if isinstance(result, list) else []
    # Deleting a document that was never indexed is fine.
    real_errors = [e for e in errors if not (e.get("delete", {}).get("status") == 404)]
    if real_errors:
        log.error("search_bulk_errors", count=len(real_errors), sample=str(real_errors[:2])[:500])
    return IndexResult(indexed=len(docs), deleted=len(remove), errors=len(real_errors))


async def index_products(
    session: AsyncSession, client: AsyncOpenSearch, product_ids: Sequence[uuid.UUID], *, refresh: bool = False
) -> IndexResult:
    index = await ensure_index(client)
    total = IndexResult()
    ids = list(dict.fromkeys(product_ids))
    for i in range(0, len(ids), BATCH):
        docs, remove = await build_documents(session, ids[i : i + BATCH])
        r = await _bulk(client, index, docs, remove, refresh)
        total.indexed += r.indexed
        total.deleted += r.deleted
        total.errors += r.errors
    return total


async def reindex_all(session: AsyncSession, client: AsyncOpenSearch) -> dict[str, Any]:
    started = await session.scalar(select(func.now()))
    old = await current_index(client)
    new = await _create_index(client)
    count = 0
    last_id: uuid.UUID | None = None
    while True:  # keyset pagination over searchable products
        q = (
            select(Product.id)
            .where(Product.status.in_(SEARCHABLE_STATUSES))
            .order_by(Product.id)
            .limit(BATCH)
        )
        if last_id:
            q = q.where(Product.id > last_id)
        ids = list(await session.scalars(q))
        if not ids:
            break
        docs, _ = await build_documents(session, ids)
        await _bulk(client, new, docs, [], refresh=False)
        count += len(docs)
        last_id = ids[-1]
    await client.indices.refresh(index=new)

    actions: list[dict[str, Any]] = [{"add": {"index": new, "alias": products_alias()}}]
    if old:
        actions.insert(0, {"remove": {"index": old, "alias": products_alias()}})
    await client.indices.update_aliases(body={"actions": actions})  # atomic swap

    # Replay anything changed while we were building (it went to the old index).
    changed = list(await session.scalars(select(Product.id).where(Product.updated_at >= started)))
    if changed:
        await index_products(session, client, changed)
    if old:
        await client.indices.delete(index=old, ignore_unavailable=True)
    log.info("search_reindexed", index=new, documents=count, replayed=len(changed))
    return {"index": new, "documents": count, "replayed": len(changed), "previous_index": old}


async def index_status(session: AsyncSession, client: AsyncOpenSearch) -> dict[str, Any]:
    from app.modules.search.maintenance import read_only_blocked, unused_product_indices

    db_count = await session.scalar(
        select(func.count()).select_from(Product).where(Product.status.in_(SEARCHABLE_STATUSES))
    )
    try:
        health = await client.cluster.health()
        name = await current_index(client)
        docs = (await client.count(index=name))["count"] if name else 0
        blocked = await read_only_blocked(client)
        unused = await unused_product_indices(client)
    except Exception as exc:  # report, don't raise: this is a status endpoint
        return {
            "available": False,
            "error": f"{type(exc).__name__}",
            "db_searchable_products": db_count,
            "read_only_blocked": False,
            "unused_index_count": 0,
        }
    index_version = _version_of(name)
    return {
        "available": True,
        "cluster_status": health.get("status"),
        "alias": products_alias(),
        "index": name,
        "documents": docs,
        "db_searchable_products": db_count,
        "in_sync": docs == db_count,
        "mapping_version": MAPPING_VERSION,
        "index_mapping_version": index_version,
        # The code expects a newer index layout: only a full rebuild applies it.
        "outdated": index_version != MAPPING_VERSION,
        "read_only_blocked": blocked,
        "unused_index_count": len(unused),
    }


def _version_of(index: str | None) -> int | None:
    """`bazarify-products-v5-2026...` -> 5."""
    m = re.search(r"-v(\d+)-\d+$", index or "")
    return int(m.group(1)) if m else None
