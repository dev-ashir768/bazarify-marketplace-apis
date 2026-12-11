"""Orio cities (OMS destination_city_id) from POST <ORIO_CITIES_URL> with a fixed body.

Reply: a JSON list of {id, country_id, province_id, city_name, ...}. Names are matched
case-insensitively; a name listed twice (e.g. two "Alipur"s) is ambiguous and only usable via
ORIO_CITY_IDS. The list is cached per process for CACHE_SECONDS.
"""

import time
from typing import Any

import httpx

from app.core.config import get_settings
from app.modules.providers.adapters.http import ProviderHttpClient, ProviderHttpError

CACHE_SECONDS = 6 * 3600
# Tests point this at an httpx.MockTransport; None = real network.
default_transport: httpx.AsyncBaseTransport | None = None

_cache: tuple[float, dict[str, int]] | None = None


class CitiesError(Exception):
    pass


def _key(name: str) -> str:
    return " ".join(name.split()).lower()


def parse(rows: Any) -> dict[str, int]:
    if not isinstance(rows, list):
        raise CitiesError("cities: reply is not a list")
    out: dict[str, int] = {}
    seen: set[str] = set()
    for r in rows:
        if not isinstance(r, dict) or not r.get("city_name") or not isinstance(r.get("id"), int):
            continue
        k = _key(str(r["city_name"]))
        if k in seen:
            out.pop(k, None)  # ambiguous
            continue
        seen.add(k)
        out[k] = r["id"]
    return out


async def fetch() -> dict[str, int]:
    s = get_settings()
    token = s.orio_cities_token.get_secret_value().strip() if s.orio_cities_token else ""
    if not token:
        raise CitiesError("ORIO_CITIES_TOKEN is not set in the API's .env")
    http = ProviderHttpClient(
        s.orio_cities_url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=30.0,
        max_attempts=3,
        transport=default_transport,
    )
    try:
        resp = await http.request("POST", "", json=s.orio_cities_body)
        return parse(resp.json())
    except ProviderHttpError as exc:
        raise CitiesError(f"cities: {exc}") from exc
    except ValueError as exc:
        raise CitiesError("cities: reply is not JSON") from exc
    finally:
        await http.aclose()


async def city_id(name: str) -> int | None:
    """OMS city id for a checkout city name: ORIO_CITY_IDS first, then Orio's list."""
    global _cache
    key = _key(name)
    overrides = {_key(k): v for k, v in get_settings().orio_city_ids.items()}
    if key in overrides:
        return overrides[key]
    if _cache is None or time.monotonic() - _cache[0] > CACHE_SECONDS:
        _cache = (time.monotonic(), await fetch())
    return _cache[1].get(key)


def clear_cache() -> None:
    global _cache
    _cache = None
