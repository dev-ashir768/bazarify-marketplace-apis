from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from pydantic import SecretStr

from app.core.config import get_settings
from app.modules.providers.adapters.orio import cities

API = "/api/v1"


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(get_settings(), "orio_cities_token", SecretStr("city_tok_1234"))
    monkeypatch.setattr(get_settings(), "orio_city_ids", {})
    cities.clear_cache()
    yield
    cities.clear_cache()


async def test_cities_from_orio(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"id": 2, "city_name": "lahore "}, {"id": 1, "city_name": "Karachi"}]
    monkeypatch.setattr(
        cities, "default_transport", httpx.MockTransport(lambda r: httpx.Response(200, json=rows))
    )
    r = await client.get(f"{API}/checkout/cities")
    assert r.status_code == 200 and r.json() == {"cities": ["Karachi", "lahore"], "source": "orio"}


async def test_cities_fall_back_when_orio_is_down(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cities, "default_transport", httpx.MockTransport(lambda r: httpx.Response(500, json={}))
    )
    r = await client.get(f"{API}/checkout/cities")
    assert r.status_code == 200 and r.json()["source"] == "fallback" and "Karachi" in r.json()["cities"]


async def test_unknown_city_is_refused_when_orio_orders_are_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1.public.orders import _check_city
    from app.core.exceptions import AppError

    rows = [{"id": 1, "city_name": "Karachi"}]
    monkeypatch.setattr(
        cities, "default_transport", httpx.MockTransport(lambda r: httpx.Response(200, json=rows))
    )
    await _check_city("Atlantis")  # Orio orders off: not checked
    monkeypatch.setattr(get_settings(), "orio_orders_enabled", True)
    await _check_city("karachi")
    with pytest.raises(AppError):
        await _check_city("Atlantis")
