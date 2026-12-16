"""Admin OpenSearch maintenance: clear flood-stage write locks and prune unused product indices."""

from typing import Any

from opensearchpy import AsyncOpenSearch, NotFoundError

from app.core.logging import get_logger
from app.modules.search.client import products_alias
from app.modules.search.indexer import current_index

log = get_logger(__name__)


def _product_index_pattern() -> str:
    return f"{products_alias()}*"


async def _product_index_names(client: AsyncOpenSearch) -> list[str]:
    try:
        resp = await client.indices.get(
            index=_product_index_pattern(), allow_no_indices=True, expand_wildcards="open"
        )
    except NotFoundError:
        return []
    return sorted(n for n in resp if not n.startswith("."))


async def unused_product_indices(client: AsyncOpenSearch) -> list[str]:
    """Product indices that are not the current alias target (safe to delete)."""
    live = await current_index(client)
    return [n for n in await _product_index_names(client) if n != live]


async def read_only_blocked(client: AsyncOpenSearch) -> bool:
    """True if any product index or the cluster has the flood-stage write lock."""
    try:
        cluster = await client.cluster.get_settings(include_defaults=False, flat_settings=True)
        for section in ("persistent", "transient"):
            if (cluster.get(section) or {}).get("cluster.blocks.read_only_allow_delete") in ("true", True):
                return True
    except Exception as exc:
        log.warning("search_cluster_settings_failed", error=f"{type(exc).__name__}: {exc}")

    names = await _product_index_names(client)
    if not names:
        return False
    settings = await client.indices.get_settings(index=",".join(names), flat_settings=True)
    for meta in settings.values():
        if (meta.get("settings") or {}).get("index.blocks.read_only_allow_delete") == "true":
            return True
    return False


async def clear_read_only(client: AsyncOpenSearch) -> dict[str, Any]:
    """Clear flood-stage / disk write locks on product indices and the cluster."""
    names = await _product_index_names(client)
    cleared_indices: list[str] = []
    if names:
        await client.indices.put_settings(
            index=",".join(names),
            body={"index.blocks.read_only_allow_delete": None},
        )
        cleared_indices = names
    await client.cluster.put_settings(
        body={
            "persistent": {"cluster.blocks.read_only_allow_delete": None},
            "transient": {"cluster.blocks.read_only_allow_delete": None},
        }
    )
    still = await read_only_blocked(client)
    log.info("search_read_only_cleared", indices=len(cleared_indices), still_blocked=still)
    return {"cleared_indices": cleared_indices, "still_blocked": still}


async def prune_unused_indices(client: AsyncOpenSearch) -> dict[str, Any]:
    """Delete product indices that are not behind the live alias."""
    unused = await unused_product_indices(client)
    deleted: list[str] = []
    for name in unused:
        await client.indices.delete(index=name, ignore_unavailable=True)
        deleted.append(name)
    log.info("search_indices_pruned", deleted=deleted, kept=await current_index(client))
    return {"deleted": deleted, "kept": await current_index(client)}
