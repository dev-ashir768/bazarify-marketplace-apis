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

# (loaded at, name key -> id, display names for checkout)
_cache: tuple[float, dict[str, int], list[str]] | None = None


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


def display_names(rows: Any) -> list[str]:
    """Names a customer can pick: unambiguous ones, as Orio spells them, A-Z."""
    usable = parse(rows)
    out: dict[str, str] = {}
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and r.get("city_name"):
            name = " ".join(str(r["city_name"]).split())
            if _key(name) in usable:
                out.setdefault(_key(name), name)
    return sorted(out.values(), key=str.lower)


async def fetch() -> dict[str, int]:
    return parse(await _fetch_rows())


async def _fetch_rows() -> Any:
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
        return resp.json()
    except ProviderHttpError as exc:
        raise CitiesError(f"cities: {exc}") from exc
    except ValueError as exc:
        raise CitiesError("cities: reply is not JSON") from exc
    finally:
        await http.aclose()


async def city_id(name: str) -> int | None:
    """OMS city id for a checkout city name: ORIO_CITY_IDS first, then Orio's list."""
    key = _key(name)
    overrides = {_key(k): v for k, v in get_settings().orio_city_ids.items()}
    if key in overrides:
        return overrides[key]
    return (await _load())[1].get(key)


async def names() -> list[str]:
    """Cities for the checkout dropdown: Orio's list plus ORIO_CITY_IDS names."""
    listed = (await _load())[2]
    extra = [k.title() for k in get_settings().orio_city_ids if _key(k) not in {_key(n) for n in listed}]
    return sorted([*listed, *extra], key=str.lower)


async def _load() -> tuple[float, dict[str, int], list[str]]:
    global _cache
    if _cache is None or time.monotonic() - _cache[0] > CACHE_SECONDS:
        rows = await _fetch_rows()
        _cache = (time.monotonic(), parse(rows), display_names(rows))
    return _cache


def clear_cache() -> None:
    global _cache
    _cache = None
