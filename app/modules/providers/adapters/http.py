"""Resilient HTTP client shared by adapters: timeouts, retries, exponential backoff, 429 handling."""

import asyncio
import random
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from app.core.logging import get_logger

log = get_logger(__name__)

RETRY_STATUS = {429, 500, 502, 503, 504}


class ProviderHttpError(Exception):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    value = resp.headers.get("Retry-After")
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        return max(0.0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError):
        return None


class ProviderHttpClient:
    def __init__(
        self,
        base_url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
        max_attempts: int = 5,
        backoff_base: float = 1.0,
        backoff_max: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"User-Agent": "bazarify-sync/1.0", **(headers or {})},
            timeout=httpx.Timeout(timeout, connect=10.0),
            follow_redirects=False,
            transport=transport,
        )
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max

    async def request(
        self, method: str, url: str, *, max_attempts: int | None = None, **kwargs: Any
    ) -> httpx.Response:
        """max_attempts=1 for calls that must not be repeated (e.g. creating an order)."""
        attempts = max_attempts or self.max_attempts
        for attempt in range(1, attempts + 1):
            delay: float | None = None
            try:
                resp = await self._client.request(method, url, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt == attempts:
                    raise ProviderHttpError(f"{method} {url} failed: {exc!r}") from exc
                log.warning("provider_http_retry", url=url, attempt=attempt, error=repr(exc))
            else:
                if resp.status_code not in RETRY_STATUS:
                    if resp.is_error:
                        raise ProviderHttpError(f"{method} {url} -> {resp.status_code}", resp.status_code)
                    return resp
                if attempt == attempts:
                    raise ProviderHttpError(f"{method} {url} -> {resp.status_code}", resp.status_code)
                delay = _retry_after_seconds(resp)
                log.warning("provider_http_retry", url=url, attempt=attempt, status=resp.status_code)
            if delay is None:
                exp = min(self.backoff_max, self.backoff_base * 2 ** (attempt - 1))
                delay = random.uniform(0, exp)  # noqa: S311 - full jitter
            await asyncio.sleep(min(delay, self.backoff_max))
        raise AssertionError("unreachable")

    async def get_json(self, url: str, **kwargs: Any) -> Any:
        return (await self.request("GET", url, **kwargs)).json()

    async def aclose(self) -> None:
        await self._client.aclose()
