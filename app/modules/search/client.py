"""OpenSearch client. PostgreSQL stays the source of truth; the index is a rebuildable projection."""

from opensearchpy import AsyncOpenSearch

from app.core.config import get_settings

_client: AsyncOpenSearch | None = None


def products_alias() -> str:
    return f"{get_settings().opensearch_index_prefix}-products"


def new_client() -> AsyncOpenSearch:
    s = get_settings()
    return AsyncOpenSearch(
        hosts=[s.opensearch_url],
        timeout=s.opensearch_timeout_s,
        max_retries=2,
        retry_on_timeout=True,
    )


def get_client() -> AsyncOpenSearch:
    """Process-wide client for the API (one event loop). Workers use `new_client()` per task."""
    global _client
    if _client is None:
        _client = new_client()
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.close()
        _client = None
