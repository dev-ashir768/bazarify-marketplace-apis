"""Unit tests for OpenSearch admin maintenance helpers (mocked client)."""

from unittest.mock import AsyncMock

import pytest

from app.modules.search import maintenance as m


@pytest.fixture(autouse=True)
def _prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "products_alias", lambda: "bazarify_test-products")


@pytest.mark.asyncio
async def test_unused_skips_live_alias_target(monkeypatch: pytest.MonkeyPatch) -> None:
    client = AsyncMock()
    client.indices.get = AsyncMock(
        return_value={
            "bazarify_test-products-v5-live": {},
            "bazarify_test-products-v4-old": {},
            ".system": {},
        }
    )
    monkeypatch.setattr(m, "current_index", AsyncMock(return_value="bazarify_test-products-v5-live"))
    unused = await m.unused_product_indices(client)
    assert unused == ["bazarify_test-products-v4-old"]


@pytest.mark.asyncio
async def test_clear_read_only_clears_indices_and_cluster() -> None:
    client = AsyncMock()
    client.indices.get = AsyncMock(return_value={"bazarify_test-products-v5-live": {}})
    client.indices.put_settings = AsyncMock()
    client.cluster.put_settings = AsyncMock()
    client.cluster.get_settings = AsyncMock(return_value={"persistent": {}, "transient": {}})
    client.indices.get_settings = AsyncMock(
        return_value={"bazarify_test-products-v5-live": {"settings": {}}}
    )

    result = await m.clear_read_only(client)

    client.indices.put_settings.assert_awaited_once()
    assert client.indices.put_settings.await_args.kwargs["body"] == {
        "index.blocks.read_only_allow_delete": None
    }
    client.cluster.put_settings.assert_awaited_once()
    assert result["still_blocked"] is False
    assert result["cleared_indices"] == ["bazarify_test-products-v5-live"]


@pytest.mark.asyncio
async def test_prune_deletes_only_unused(monkeypatch: pytest.MonkeyPatch) -> None:
    client = AsyncMock()
    client.indices.get = AsyncMock(
        return_value={
            "bazarify_test-products-v5-live": {},
            "bazarify_test-products-v4-old": {},
        }
    )
    client.indices.delete = AsyncMock()
    monkeypatch.setattr(m, "current_index", AsyncMock(return_value="bazarify_test-products-v5-live"))

    result = await m.prune_unused_indices(client)

    client.indices.delete.assert_awaited_once_with(
        index="bazarify_test-products-v4-old", ignore_unavailable=True
    )
    assert result["deleted"] == ["bazarify_test-products-v4-old"]
    assert result["kept"] == "bazarify_test-products-v5-live"
