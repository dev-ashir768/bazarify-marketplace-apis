"""Phase 5: OpenSearch indexing, search, facets, suggestions, reindex, fallback.

Requires local OpenSearch (`make infra`); skipped otherwise. Uses the `bazarify_test-*` indices.
"""

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient
from opensearchpy import AsyncOpenSearch
from opensearchpy.exceptions import ConnectionError as OSConnectionError

from app.modules.search import client as search_client
from app.modules.search.client import products_alias
from app.modules.search.indexer import index_products, index_status, reindex_all
from app.modules.search.query import SearchParams
from app.modules.search.service import SearchService
from tests.integration.test_catalog import _products_for, _provider, _sync_and_normalize

API = "/api/v1"
SEED = 800_000  # products "<Maker> Gadget 800000".."800011"; every 4th has sizes S/M/L
_CATALOG: dict[str, Any] = {}


@pytest.fixture
async def os_client() -> AsyncIterator[AsyncOpenSearch]:
    c = search_client.get_client()
    try:
        await c.cluster.health()
    except Exception:
        pytest.skip("OpenSearch not reachable; run `make infra`")
    yield c


@pytest.fixture
async def catalog(sessionmaker: Any, os_client: AsyncOpenSearch) -> dict[str, Any]:
    """Provider + 12 products, built once per test run and (re)indexed for every test."""
    if not _CATALOG:
        await os_client.indices.delete(index=f"{products_alias()}*", ignore_unavailable=True)  # fresh run
        pid = await _provider(sessionmaker, product_count=12, catalog_seed=SEED, id_prefix="SRCH")
        await _sync_and_normalize(sessionmaker, pid)
        _CATALOG.update(provider_id=str(pid), products=await _products_for(sessionmaker, pid))
    async with sessionmaker() as s:
        result = await index_products(s, os_client, [p.id for p in _CATALOG["products"]], refresh=True)
    assert result.errors == 0 and result.indexed == 12
    return _CATALOG


async def _search(sm: Any, client: AsyncOpenSearch, catalog: dict[str, Any], **kw: Any) -> Any:
    async with sm() as s:
        return await SearchService(s, client).search(SearchParams(provider_id=catalog["provider_id"], **kw))


async def test_typo_tolerant_and_code_search(
    sessionmaker: Any, os_client: AsyncOpenSearch, catalog: Any
) -> None:
    exact = await _search(sessionmaker, os_client, catalog, q="Gadget 800003")
    assert exact.items[0].title.endswith("Gadget 800003")

    typo = await _search(sessionmaker, os_client, catalog, q="Gadgte 800003")  # transposed letters
    assert typo.items and typo.items[0].title.endswith("Gadget 800003")

    by_sku = await _search(sessionmaker, os_client, catalog, q="gad 800005")  # SKU "GAD-800005"
    assert by_sku.items[0].title.endswith("Gadget 800005")


async def test_filters_sort_and_facets(sessionmaker: Any, os_client: AsyncOpenSearch, catalog: Any) -> None:
    everything = await _search(sessionmaker, os_client, catalog)
    assert everything.total == 12 and everything.facets is not None
    root = everything.items[0].category.path.split("/")[0]
    by_cat = await _search(sessionmaker, os_client, catalog, category=root)
    assert 0 < by_cat.total <= 12 and all(i.category.path.startswith(root) for i in by_cat.items)

    asc = await _search(sessionmaker, os_client, catalog, sort="price_asc")
    prices = [i.min_price for i in asc.items]
    assert prices == sorted(prices)

    cheap = await _search(sessionmaker, os_client, catalog, max_price=prices[2])
    assert all(i.min_price <= prices[2] for i in cheap.items)

    sized = await _search(sessionmaker, os_client, catalog, attrs={"size": ["M"]})
    assert sized.total == 3  # 800000, 800004, 800008
    assert {v.value for v in sized.facets.attributes["size"]} == {"S", "M", "L"}


async def test_suggest_and_did_you_mean(sessionmaker: Any, os_client: AsyncOpenSearch, catalog: Any) -> None:
    async with sessionmaker() as s:
        sug = await SearchService(s, os_client).suggest("Gadget 80000")
    assert sug.products and all("Gadget" in p.title for p in sug.products)

    res = await _search(sessionmaker, os_client, catalog, q="Gadgxt")
    assert res.total >= 1  # fuzzy still finds it


async def test_hidden_product_removed_and_reindex_swaps_alias(
    sessionmaker: Any, os_client: AsyncOpenSearch, catalog: Any
) -> None:
    from app.modules.catalog.models import Product, ProductStatus

    target = catalog["products"][0]
    async with sessionmaker() as s:
        p = await s.get(Product, target.id)
        p.status = ProductStatus.HIDDEN
        await s.commit()
        await index_products(s, os_client, [target.id], refresh=True)
    after = await _search(sessionmaker, os_client, catalog)
    assert after.total == 11 and str(target.id) not in {i.id for i in after.items}

    async with sessionmaker() as s:
        before = (await index_status(s, os_client))["index"]
        result = await reindex_all(s, os_client)
        status = await index_status(s, os_client)
    assert result["previous_index"] == before and status["index"] == result["index"] != before
    assert status["in_sync"] is True
    assert not await os_client.indices.exists(index=before)  # old index dropped

    async with sessionmaker() as s:  # restore for other tests
        from app.modules.catalog.repository import CatalogRepository

        p = await s.get(Product, target.id)
        p.status = ProductStatus.INACTIVE
        await CatalogRepository(s).refresh_aggregates([target.id])
        await s.commit()


async def test_falls_back_to_database_when_opensearch_down(
    sessionmaker: Any, os_client: AsyncOpenSearch, catalog: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _down(*a: Any, **k: Any) -> Any:
        raise OSConnectionError("N/A", "down", None)

    monkeypatch.setattr(os_client, "search", _down)
    async with sessionmaker() as s:
        res = await SearchService(s, os_client).search(SearchParams(q="Gadget 800007"))
    assert res.degraded is True and res.items and res.items[0].title.endswith("Gadget 800007")


async def test_search_api(client: AsyncClient, admin_headers: dict[str, str], catalog: Any) -> None:
    r = await client.get(
        f"{API}/products/search", params={"q": "Gadget 800002", "attr": "size:M", "limit": 5}
    )
    assert r.status_code == 200
    body = r.json()
    assert {"items", "total", "facets", "did_you_mean", "degraded"} <= body.keys()

    assert (await client.get(f"{API}/products/search", params={"attr": "broken"})).status_code == 400
    assert (
        await client.get(f"{API}/products/search", params={"offset": 9999, "limit": 10})
    ).status_code == 400

    sug = await client.get(f"{API}/products/suggest", params={"q": "Gadg"})
    assert sug.status_code == 200 and "products" in sug.json()

    # Product detail route still works next to /products/search.
    pid = catalog["products"][1].id
    assert (await client.get(f"{API}/products/{pid}")).status_code == 200

    from app.workers.dispatch import reindex_lock_key, sync_redis

    sync_redis().delete(reindex_lock_key())
    st = await client.get(f"{API}/admin/search/status", headers=admin_headers)
    body = st.json()
    assert st.status_code == 200 and body["available"] is True and body["rebuilding"] is False
    assert body["index_mapping_version"] == body["mapping_version"] and body["outdated"] is False
    assert "read_only_blocked" in body and "unused_index_count" in body
    try:
        rx = await client.post(f"{API}/admin/search/reindex", headers=admin_headers)
        assert rx.status_code == 202
        # One rebuild at a time.
        assert (await client.post(f"{API}/admin/search/reindex", headers=admin_headers)).status_code == 409
        st = await client.get(f"{API}/admin/search/status", headers=admin_headers)
        assert st.json()["rebuilding"] is True
        assert (
            await client.post(f"{API}/admin/search/prune-indices", headers=admin_headers)
        ).status_code == 409
    finally:
        sync_redis().delete(reindex_lock_key())


async def test_clear_read_only_and_prune_unused(
    client: AsyncClient, admin_headers: dict[str, str], os_client: AsyncOpenSearch, catalog: Any
) -> None:
    from app.modules.search.client import products_alias
    from app.modules.search.index import index_body
    from app.workers.dispatch import reindex_lock_key, sync_redis

    sync_redis().delete(reindex_lock_key())
    live = (await client.get(f"{API}/admin/search/status", headers=admin_headers)).json()["index"]
    assert live

    orphan = f"{products_alias()}-v0-orphan-test"
    await os_client.indices.create(index=orphan, body=index_body())
    await os_client.indices.put_settings(index=live, body={"index.blocks.read_only_allow_delete": True})

    st = (await client.get(f"{API}/admin/search/status", headers=admin_headers)).json()
    assert st["read_only_blocked"] is True
    assert st["unused_index_count"] >= 1

    cleared = await client.post(f"{API}/admin/search/clear-read-only", headers=admin_headers)
    assert cleared.status_code == 200
    assert cleared.json()["still_blocked"] is False

    pruned = await client.post(f"{API}/admin/search/prune-indices", headers=admin_headers)
    assert pruned.status_code == 200
    body = pruned.json()
    assert orphan in body["deleted"]
    assert body["kept"] == live
    assert not await os_client.indices.exists(index=orphan)

    st = (await client.get(f"{API}/admin/search/status", headers=admin_headers)).json()
    assert st["read_only_blocked"] is False


async def test_diversify_category_round_robins_roots(
    client: AsyncClient, sessionmaker: Any, os_client: AsyncOpenSearch, catalog: Any
) -> None:
    """Unfiltered diversify=category should not return a single-category first page when 2+ roots exist."""
    from sqlalchemy import select

    from app.modules.catalog.models import Category, Product

    async with sessionmaker() as s:
        roots = list(await s.scalars(select(Category).where(Category.parent_id.is_(None))))
        if len(roots) < 2:
            pytest.skip("need 2+ root categories for diversify")
        # Ensure at least one catalog product sits under two different roots if possible.
        products = list(
            await s.scalars(select(Product).where(Product.id.in_([p.id for p in catalog["products"]])))
        )
        by_root: dict[str, int] = {}
        for p in products:
            cat = await s.get(Category, p.category_id) if p.category_id else None
            if not cat:
                continue
            root = cat.path.split("/")[0]
            by_root[root] = by_root.get(root, 0) + 1
        if len(by_root) < 2:
            pytest.skip("catalog products span only one root category")

    plain = await client.get(f"{API}/products/search", params={"sort": "popularity", "limit": 12})
    mixed = await client.get(
        f"{API}/products/search", params={"sort": "popularity", "limit": 12, "diversify": "category"}
    )
    assert plain.status_code == 200 and mixed.status_code == 200
    mixed_items = mixed.json()["items"]
    assert mixed_items
    roots_seen = []
    for item in mixed_items:
        path = (item.get("category") or {}).get("path") or ""
        roots_seen.append(path.split("/")[0] if path else "")
    # First two slots should come from different roots when both have stock.
    assert roots_seen[0] != roots_seen[1]


async def test_indexing_is_batched_and_debounced(sent_tasks: list[Any]) -> None:
    from app.workers.dispatch import enqueue_search_index, flush_flag_key, pending_key, sync_redis

    r = sync_redis()
    r.delete(pending_key(), flush_flag_key())
    ids = [str(uuid.uuid4()) for _ in range(30)]
    for chunk in (ids[:10], ids[10:20], ids[20:]):  # e.g. three image jobs finishing
        enqueue_search_index(chunk)
    flushes = [n for n, _, _ in sent_tasks if n.endswith("flush_pending_index")]
    assert len(flushes) == 1  # one debounced flush for all three
    assert set(r.smembers(pending_key())) == set(ids)
    r.delete(pending_key(), flush_flag_key())
