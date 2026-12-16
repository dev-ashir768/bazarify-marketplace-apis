"""Phase 7: behavior tracking, wishlist, engagement stats, ranking engine, recommendations."""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import func, select, update

from app.modules.catalog.models import Product
from app.modules.ranking.engine import RankingEngine
from app.modules.ranking.models import ProductRanking, ProductRankingHistory
from app.modules.recommendations.jobs import compute_related
from app.modules.recommendations.models import RecommendationResult
from app.modules.search.documents import build_documents
from app.modules.tracking.models import EventType, ProductEvent, ProductStats, SearchEvent
from app.modules.tracking.stats import refresh_product_stats
from tests.integration.test_catalog import _products_for, _provider, _sync_and_normalize

API = "/api/v1"


async def _catalog(sm: Any, seed: int, count: int = 6) -> list[str]:
    pid = await _provider(sm, product_count=count, catalog_seed=seed, id_prefix=f"E{seed}")
    await _sync_and_normalize(sm, pid)
    return sorted(str(p.id) for p in await _products_for(sm, pid))


def _sid() -> dict[str, str]:
    return {"X-Session-Id": uuid.uuid4().hex}


async def _views(client: AsyncClient, session: dict[str, str], *pids: str) -> None:
    r = await client.post(
        f"{API}/events",
        headers=session,
        json={"events": [{"event_type": "view", "product_id": p, "source": "direct"} for p in pids]},
    )
    assert r.status_code == 202, r.text


async def test_event_ingest_and_recently_viewed(sessionmaker: Any, client: AsyncClient) -> None:
    a, b, c, *_ = await _catalog(sessionmaker, 960_000)
    s = _sid()
    assert (
        await client.post(f"{API}/events", json={"events": [{"event_type": "view", "product_id": a}]})
    ).status_code == 400
    bad = await client.post(
        f"{API}/events", headers=s, json={"events": [{"event_type": "purchase", "product_id": a}]}
    )
    assert bad.status_code == 422  # purchases are server-side only

    r = await client.post(
        f"{API}/events",
        headers=s,
        json={
            "events": [
                {"event_type": "view", "product_id": a},
                {"event_type": "click", "product_id": b, "source": "search", "context": {"position": 2}},
                {"event_type": "view", "product_id": str(uuid.uuid4())},  # unknown product: dropped
            ]
        },
    )
    assert r.json() == {"accepted": 2, "dropped": 1}
    await _views(client, s, c)
    await _views(client, s, a)  # re-view moves it to the front

    recent = (await client.get(f"{API}/recommendations/recently-viewed", headers=s)).json()
    assert [i["id"] for i in recent] == [a, c]  # views only, newest first


async def test_wishlist(sessionmaker: Any, client: AsyncClient) -> None:
    a, b, *_ = await _catalog(sessionmaker, 961_000)
    creds = {"email": f"w-{uuid.uuid4().hex[:8]}@example.com", "password": "wishlist-pass-1"}
    await client.post(f"{API}/auth/register", json=creds)
    token = (await client.post(f"{API}/auth/login", json=creds)).json()["access_token"]
    h = {"Authorization": f"Bearer {token}"}

    assert (await client.get(f"{API}/users/wishlist")).status_code == 401
    for p in (a, b, a):  # idempotent
        assert (await client.put(f"{API}/users/wishlist/{p}", headers=h)).status_code == 204
    assert (await client.put(f"{API}/users/wishlist/{uuid.uuid4()}", headers=h)).status_code == 404
    assert {i["id"] for i in (await client.get(f"{API}/users/wishlist", headers=h)).json()} == {a, b}
    await client.delete(f"{API}/users/wishlist/{a}", headers=h)
    assert [i["id"] for i in (await client.get(f"{API}/users/wishlist", headers=h)).json()] == [b]

    async with sessionmaker() as s:
        types = list(
            await s.scalars(
                select(ProductEvent.event_type)
                .where(ProductEvent.product_id == uuid.UUID(a))
                .order_by(ProductEvent.id)
            )
        )
    assert types == [EventType.WISHLIST_ADD, EventType.WISHLIST_REMOVE]  # recorded server-side, once each


async def test_stats_related_ranking_and_recommendations(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    a, b, c, d, e, f = await _catalog(sessionmaker, 962_000)
    # Visitors who view A also view B (twice -> meets min support); C only once with A.
    for _ in range(2):
        await _views(client, _sid(), a, b)
    await _views(client, _sid(), a, c)
    for _ in range(5):
        await _views(client, _sid(), d)  # D is hot right now

    async with sessionmaker() as s:
        await refresh_product_stats(s)
        await compute_related(s)
        await s.commit()
        stats = {str(st.product_id): st for st in await s.scalars(select(ProductStats))}
        rel = list(
            await s.scalars(
                select(RecommendationResult.related_product_id).where(
                    RecommendationResult.product_id == uuid.UUID(a), RecommendationResult.kind == "related"
                )
            )
        )
    assert stats[d].views_24h == 5
    assert stats[d].popularity_score > stats[b].popularity_score  # 5 views beat 2
    assert stats[d].trending_score > 0
    assert [str(r) for r in rel] == [b]  # C below min support

    related = (await client.get(f"{API}/products/{a}/related", params={"limit": 3})).json()
    assert related["kind"] == "related" and related["items"][0]["id"] == b

    trending = (await client.get(f"{API}/recommendations/trending", params={"limit": 50})).json()
    assert trending["items"][0]["id"] == d

    # Ranking: score + explanation, then a category-specific rule takes over.
    async with sessionmaker() as s:
        await RankingEngine(s).compute([uuid.UUID(p) for p in (a, b, c, d, e, f)])
        await s.commit()
    explain = (await client.get(f"{API}/admin/products/{d}/ranking", headers=admin_headers)).json()
    assert 0 < explain["score"] < 1 and explain["rule"]["scope_key"] == "default"
    assert abs(sum(explain["contributions"].values()) - explain["score"]) < 0.01

    async with sessionmaker() as s:
        product = await s.get(Product, uuid.UUID(d))
        category_id = str(product.category_id)
    rule = await client.post(
        f"{API}/admin/ranking-rules",
        headers=admin_headers,
        json={"name": "Price first", "category_id": category_id, "weights": {"price_competitiveness": 1}},
    )
    assert rule.status_code == 201, rule.text
    dup = await client.post(
        f"{API}/admin/ranking-rules",
        headers=admin_headers,
        json={"name": "Another", "category_id": category_id, "weights": {"rating": 1}},
    )
    assert dup.status_code == 409
    bad = await client.post(
        f"{API}/admin/ranking-rules", headers=admin_headers, json={"name": "Bad", "weights": {"magic": 1}}
    )
    assert bad.status_code == 422

    async with sessionmaker() as s:
        await RankingEngine(s).compute([uuid.UUID(d)])
        await s.commit()
        ranking = await s.get(ProductRanking, uuid.UUID(d))
        history = await s.scalar(select(func.count()).where(ProductRankingHistory.product_id == uuid.UUID(d)))
    assert str(ranking.rule_id) == rule.json()["id"]
    assert ranking.score == ranking.factors["price_competitiveness"]
    assert history >= 1

    # Deactivate category rule so other tests use the default again.
    off = await client.patch(
        f"{API}/admin/ranking-rules/{rule.json()['id']}", headers=admin_headers, json={"is_active": False}
    )
    assert off.status_code == 200
    rules = (await client.get(f"{API}/admin/ranking-rules", headers=admin_headers)).json()
    default = next(r for r in rules if r["scope_key"] == "default")
    no = await client.patch(
        f"{API}/admin/ranking-rules/{default['id']}", headers=admin_headers, json={"is_active": False}
    )
    assert no.status_code == 400

    # Back on the default rule; search documents carry the ranking score.
    async with sessionmaker() as s:
        await RankingEngine(s).compute([uuid.UUID(d)])
        await s.commit()
        docs, _ = await build_documents(s, [uuid.UUID(d)])
    assert docs[0]["rank_score"] > 0 and docs[0]["popularity"] > 0

    status = (await client.get(f"{API}/admin/recommendations", headers=admin_headers)).json()
    assert status["runs"]["recommendations:related"]["status"] == "succeeded"


async def test_personalized_and_cold_start(sessionmaker: Any, client: AsyncClient) -> None:
    a, *_ = await _catalog(sessionmaker, 963_000)
    cold = (await client.get(f"{API}/recommendations", headers=_sid())).json()
    assert cold["kind"] == "cold_start"

    s = _sid()
    await _views(client, s, a)
    warm = (await client.get(f"{API}/recommendations", headers=s, params={"limit": 5})).json()
    assert warm["kind"] == "personalized" and warm["items"]
    assert a not in {i["id"] for i in warm["items"]}  # don't recommend what you just saw

    similar = await client.get(f"{API}/recommendations/similar/{a}")
    assert similar.status_code == 200 and a not in {i["id"] for i in similar.json()["items"]}
    assert (await client.get(f"{API}/recommendations/similar/{uuid.uuid4()}")).status_code == 404


async def test_search_events_logged(sessionmaker: Any, client: AsyncClient) -> None:
    s = _sid()
    r = (await client.get(f"{API}/products/search", headers=s, params={"q": "Gadget 963000"})).json()
    assert r["search_id"]
    browse = (await client.get(f"{API}/products/search", headers=s)).json()
    assert browse["search_id"] is None
    async with sessionmaker() as db:
        ev = await db.get(SearchEvent, uuid.UUID(r["search_id"]))
    assert ev.normalized_query == "gadget 963000" and ev.session_id == s["X-Session-Id"]


async def test_stats_decay_when_events_age_out(sessionmaker: Any, client: AsyncClient) -> None:
    (a, *_) = await _catalog(sessionmaker, 964_000, count=1)
    await _views(client, _sid(), a)
    async with sessionmaker() as s:
        await refresh_product_stats(s)
        await s.commit()
        assert (await s.get(ProductStats, uuid.UUID(a))).views_30d == 1
        await s.execute(
            update(ProductEvent)
            .where(ProductEvent.product_id == uuid.UUID(a))
            .values(created_at=func.now() - func.make_interval(0, 0, 0, 40))
        )
        await s.commit()
        await refresh_product_stats(s)
        await s.commit()
        st = await s.get(ProductStats, uuid.UUID(a), populate_existing=True)
    assert (st.views_30d, st.popularity_score) == (0, 0)


async def test_recommendations_skip_out_of_stock(sessionmaker: Any, client: AsyncClient) -> None:
    """Shelves never suggest what can't be bought; the shopper's own lists still show it."""
    a, b, *_ = await _catalog(sessionmaker, 964_000)
    session = _sid()
    for _ in range(2):
        await _views(client, _sid(), a, b)
    await _views(client, session, b)
    async with sessionmaker() as s:
        await refresh_product_stats(s)
        await compute_related(s)
        await s.execute(update(Product).where(Product.id == uuid.UUID(b)).values(in_stock=False))
        await s.commit()

    related = (await client.get(f"{API}/products/{a}/related", params={"limit": 10})).json()
    assert b not in {i["id"] for i in related["items"]}
    trending = (await client.get(f"{API}/recommendations/trending", params={"limit": 50})).json()
    assert b not in {i["id"] for i in trending["items"]}
    similar = (await client.get(f"{API}/recommendations/similar/{a}", params={"limit": 50})).json()
    assert b not in {i["id"] for i in similar["items"]}
    recent = (await client.get(f"{API}/recommendations/recently-viewed", headers=session)).json()
    assert b in {i["id"] for i in recent}  # recently viewed keeps it


async def test_admin_rankings_list(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    """All ranked products in one list (best first), filterable, so admins don't search one by one."""
    ids = await _catalog(sessionmaker, 965_000)
    async with sessionmaker() as s:
        await RankingEngine(s).compute([uuid.UUID(p) for p in ids])
        await s.commit()
        category_id = str((await s.get(Product, uuid.UUID(ids[0]))).category_id)  # type: ignore[union-attr]

    url = f"{API}/admin/rankings"
    page = (await client.get(url, headers=admin_headers, params={"limit": 100})).json()
    scores = [i["score"] for i in page["items"]]
    assert scores == sorted(scores, reverse=True) and page["total"] >= len(ids)
    in_cat = (
        await client.get(url, headers=admin_headers, params={"category_id": category_id, "limit": 100})
    ).json()
    mine = next(i for i in in_cat["items"] if i["product_id"] == ids[0])  # a small list: never paged out
    contributions = [f["contribution"] for f in mine["top_factors"]]
    assert contributions == sorted(contributions, reverse=True) and len(contributions) <= 3
    assert mine["title"] and mine["computed_at"]

    low = (await client.get(url, headers=admin_headers, params={"limit": 100, "sort": "score_asc"})).json()
    assert [i["score"] for i in low["items"]] == sorted(i["score"] for i in low["items"])

    in_cat = (
        await client.get(url, headers=admin_headers, params={"category_id": category_id, "limit": 100})
    ).json()
    assert ids[0] in {i["product_id"] for i in in_cat["items"]} and in_cat["total"] <= page["total"]
    assert (
        await client.get(url, headers=admin_headers, params={"category_id": str(uuid.uuid4())})
    ).status_code == 404
    assert (await client.get(url)).status_code == 401
