"""On-demand storefront cache bust (fire-and-forget HTTP to marketplace-website)."""

from __future__ import annotations

import threading
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from pydantic import SecretStr

from app.core import website_cache as wc


@pytest.fixture(autouse=True)
def _join_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the background worker inline so assertions see the HTTP call."""

    def immediate(target: Any, daemon: bool = False, name: str | None = None) -> threading.Thread:
        target()
        return MagicMock()

    monkeypatch.setattr(threading, "Thread", immediate)


def test_notify_noop_without_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = MagicMock(revalidate_secret=None, frontend_url="http://localhost:3000")
    monkeypatch.setattr(wc, "get_settings", lambda: settings)
    called: list[Any] = []
    monkeypatch.setattr(httpx, "Client", lambda **_: (_ for _ in ()).throw(AssertionError("no HTTP")))
    wc.notify_website_revalidate(["stores"])
    assert called == []


def test_notify_posts_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = MagicMock(
        revalidate_secret=SecretStr("test-secret"),
        frontend_url="http://localhost:3000/",
    )
    monkeypatch.setattr(wc, "get_settings", lambda: settings)

    posts: list[dict[str, Any]] = []

    class FakeClient:
        def __init__(self, **_: Any) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def post(self, url: str, json: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
            posts.append({"url": url, "json": json, "headers": headers})
            return httpx.Response(200, json={"revalidated": json["tags"]})

    monkeypatch.setattr(httpx, "Client", FakeClient)
    wc.notify_website_revalidate(["stores", "catalog", "stores", ""])

    assert len(posts) == 1
    assert posts[0]["url"] == "http://localhost:3000/api/revalidate"
    assert posts[0]["json"] == {"tags": ["stores", "catalog"]}
    assert posts[0]["headers"]["Authorization"] == "Bearer test-secret"
