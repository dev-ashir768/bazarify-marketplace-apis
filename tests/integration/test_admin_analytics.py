"""Phase 8: audit log, RBAC/user admin, analytics dashboards, category admin, readiness."""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select

from app.modules.analytics.rollup import rollup_daily
from app.modules.audit.models import AuditLog
from app.modules.ranking.engine import RankingEngine
from tests.integration.test_catalog import _products_for, _provider, _sync_and_normalize

API = "/api/v1"


async def _login(client: AsyncClient, email: str | None = None) -> tuple[dict[str, str], str, dict[str, str]]:
    creds = {"email": email or f"a-{uuid.uuid4().hex[:8]}@example.com", "password": "admin-test-pass-1"}
    r = await client.post(f"{API}/auth/register", json=creds)
    token = (await client.post(f"{API}/auth/login", json=creds)).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}, r.json()["id"], creds


async def _audit_rows(sm: Any, resource_id: str) -> list[AuditLog]:
    async with sm() as s:
        return list(
            await s.scalars(select(AuditLog).where(AuditLog.resource_id == resource_id).order_by(AuditLog.id))
        )


async def test_admin_mutations_are_audited_with_secrets_redacted(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    pid = await _provider(sessionmaker, product_count=1, catalog_seed=970_000, id_prefix="AUD")
    await _sync_and_normalize(sessionmaker, pid)
    product = (await _products_for(sessionmaker, pid))[0]

    await client.patch(f"{API}/admin/products/{product.id}", headers=admin_headers, json={"title": "Audited"})
    await client.get(
        f"{API}/admin/products/{product.id}/ranking", headers=admin_headers
    )  # reads aren't audited
    await client.put(
        f"{API}/admin/providers/{pid}/credentials",
        headers=admin_headers,
        json={"config": {"product_count": 1, "api_key": "super-secret"}},
    )
    customer, _, _ = await _login(client)
    denied = await client.patch(
        f"{API}/admin/products/{product.id}", headers=customer, json={"title": "Nope"}
    )
    assert denied.status_code == 403

    rows = await _audit_rows(sessionmaker, str(product.id))
    assert [(r.action, r.status_code) for r in rows] == [
        ("PATCH /admin/products/{product_id}", 200),
        ("PATCH /admin/products/{product_id}", 403),  # failed attempts are recorded too
    ]
    assert rows[0].actor_email and rows[0].changes == {"title": "Audited"}
    assert rows[0].resource_type == "products"

    cred_rows = await _audit_rows(sessionmaker, str(pid))
    assert cred_rows[-1].changes == {"config": "***"}
    assert "super-secret" not in str(cred_rows[-1].changes)

    listed = await client.get(
        f"{API}/admin/audit-logs", headers=admin_headers, params={"resource_id": str(product.id)}
    )
    assert listed.json()["total"] == 2
    assert (await client.get(f"{API}/admin/audit-logs", headers=customer)).status_code == 403


async def test_roles_and_users(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    perms = {p["code"] for p in (await client.get(f"{API}/admin/permissions", headers=admin_headers)).json()}
    assert {"catalog:read", "catalog:manage", "analytics:read", "users:manage", "audit:read"} <= perms

    name = f"viewer_{uuid.uuid4().hex[:6]}"
    role = await client.post(
        f"{API}/admin/roles", headers=admin_headers, json={"name": name, "permission_codes": ["catalog:read"]}
    )
    assert role.status_code == 201
    bad = await client.post(
        f"{API}/admin/roles", headers=admin_headers, json={"name": "x_bad", "permission_codes": ["nope:x"]}
    )
    assert bad.status_code == 400

    user_h, user_id, creds = await _login(client)
    assert (await client.get(f"{API}/admin/products", headers=user_h)).status_code == 403
    r = await client.patch(
        f"{API}/admin/users/{user_id}", headers=admin_headers, json={"roles": ["customer", name]}
    )
    assert sorted(r.json()["roles"]) == sorted(["customer", name])
    assert (await client.get(f"{API}/admin/products", headers=user_h)).status_code == 200  # read granted
    assert (
        await client.patch(f"{API}/admin/products/{uuid.uuid4()}", headers=user_h, json={"title": "x"})
    ).status_code == 403  # manage not granted

    roles = (await client.get(f"{API}/admin/roles", headers=admin_headers)).json()
    admin_role = next(x for x in roles if x["name"] == "super_admin")
    assert (
        await client.put(
            f"{API}/admin/roles/{admin_role['id']}/permissions",
            headers=admin_headers,
            json={"permission_codes": []},
        )
    ).status_code == 400

    found = (
        await client.get(f"{API}/admin/users", headers=admin_headers, params={"q": creds["email"]})
    ).json()
    assert found["total"] == 1

    await client.patch(f"{API}/admin/users/{user_id}", headers=admin_headers, json={"is_active": False})
    assert (await client.post(f"{API}/auth/login", json=creds)).status_code == 401
    assert (
        await client.get(f"{API}/admin/products", headers=user_h)
    ).status_code == 401  # token no longer valid

    me = (await client.get(f"{API}/users/profile", headers=admin_headers)).json()
    self_lock = await client.patch(
        f"{API}/admin/users/{me['id']}", headers=admin_headers, json={"is_active": False}
    )
    assert self_lock.status_code == 400


async def test_analytics_dashboards(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    pid = await _provider(sessionmaker, product_count=2, catalog_seed=971_000, id_prefix="ANL")
    await _sync_and_normalize(sessionmaker, pid)
    a, b = sorted(str(p.id) for p in await _products_for(sessionmaker, pid))
    session = {"X-Session-Id": uuid.uuid4().hex}

    search = (
        await client.get(f"{API}/products/search", headers=session, params={"q": "Gadget 971000"})
    ).json()
    nothing = await client.get(f"{API}/products/search", headers=session, params={"q": "zzzqqq nothing"})
    assert nothing.json()["total"] == 0
    events = [
        {"event_type": "view", "product_id": a},
        {
            "event_type": "click",
            "product_id": a,
            "source": "search",
            "context": {"search_id": search["search_id"]},
        },
        {
            "event_type": "click",
            "product_id": b,
            "source": "recommendation",
            "context": {"rec_kind": "related"},
        },
        {"event_type": "add_to_cart", "product_id": b},
    ]
    assert (await client.post(f"{API}/events", headers=session, json={"events": events})).status_code == 202

    async with sessionmaker() as s:
        assert await rollup_daily(s) >= 2
        assert await rollup_daily(s) >= 2  # idempotent re-run
        await RankingEngine(s).compute([uuid.UUID(a), uuid.UUID(b)])
        await s.commit()

    h = admin_headers
    overview = (await client.get(f"{API}/admin/analytics", headers=h)).json()
    assert overview["active_products"] >= 2 and overview["searches_24h"] >= 2

    prod = (await client.get(f"{API}/admin/analytics/products/{a}", headers=h, params={"days": 7})).json()
    assert len(prod["daily"]) == 7 and prod["totals"]["views"] == 1 and prod["totals"]["clicks"] == 1
    assert prod["product"]["rank_score"] is not None

    products = (await client.get(f"{API}/admin/analytics/products", headers=h, params={"limit": 100})).json()
    assert a in {str(p["id"]) for p in products["most_viewed"]}
    assert b in {str(p["id"]) for p in products["most_added_to_cart"]}

    srch = (await client.get(f"{API}/admin/analytics/search", headers=h, params={"limit": 100})).json()
    assert srch["searches"] >= 2 and srch["click_through_pct"] > 0
    assert "zzzqqq nothing" in {q["query"] for q in srch["zero_result_queries"]}

    recs = (await client.get(f"{API}/admin/analytics/recommendations", headers=h)).json()
    related = next(r for r in recs if r["kind"] == "related")
    assert related["clicks"] >= 1 and related["carts_after_click"] >= 1

    eng = (await client.get(f"{API}/admin/analytics/engagement", headers=h, params={"days": 3})).json()
    assert len(eng) == 3 and eng[-1]["visitors"] >= 1

    for panel in ("sync", "ranking", "images"):
        assert (await client.get(f"{API}/admin/analytics/{panel}", headers=h)).status_code == 200

    customer, _, _ = await _login(client)
    assert (await client.get(f"{API}/admin/analytics", headers=customer)).status_code == 403


async def test_category_rename(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str], sent_tasks: list[Any]
) -> None:
    pid = await _provider(sessionmaker, product_count=2, catalog_seed=972_000, id_prefix="BRD")
    await _sync_and_normalize(sessionmaker, pid)
    p1, _ = await _products_for(sessionmaker, pid)
    renamed = await client.patch(
        f"{API}/admin/categories/{p1.category_id}", headers=admin_headers, json={"name": "Renamed"}
    )
    assert renamed.status_code == 200 and renamed.json()["name"] == "Renamed"


async def test_readiness_reports_dependencies(client: AsyncClient) -> None:
    r = (await client.get("/ready")).json()
    assert r == {"status": "ok", "database": "up", "redis": "up", "search": "up"}


async def test_orders_analytics(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    r = await client.get(f"{API}/admin/analytics/orders", headers=admin_headers, params={"days": 7})
    assert r.status_code == 200
    data = r.json()
    assert data["days"] == 7 and len(data["series"]) == 7
    assert {"day", "orders", "order_value", "delivered", "cancelled"} <= set(data["series"][0])
    assert data["orders"] == sum(d["orders"] for d in data["series"])
    assert (
        await client.get(f"{API}/admin/analytics/orders", params={"days": 0}, headers=admin_headers)
    ).status_code == 422


async def test_executive_dashboard(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    """One call for the CEO dashboard: KPIs with previous period, daily trend, funnel and panels."""
    from app.modules.tracking.models import EventType, ProductEvent

    pid = await _provider(sessionmaker, product_count=2, catalog_seed=975_000, id_prefix="EXE")
    await _sync_and_normalize(sessionmaker, pid)
    product = (await _products_for(sessionmaker, pid))[0]
    who = f"exec-{uuid.uuid4().hex[:8]}"
    async with sessionmaker() as s:
        s.add_all(
            [
                ProductEvent(event_type=EventType.VIEW, product_id=product.id, session_id=who),
                ProductEvent(event_type=EventType.ADD_TO_CART, product_id=product.id, session_id=who),
            ]
        )
        await s.commit()

    url = f"{API}/admin/analytics/executive"
    data = (await client.get(url, headers=admin_headers, params={"days": 7})).json()
    assert data["days"] == 7 and len(data["daily"]) == 7
    assert {"gmv", "orders", "aov", "visitors", "conversion", "cancel_rate", "customers"} <= set(data["kpis"])
    assert all({"value", "previous"} == set(v) for v in data["kpis"].values())
    assert data["kpis"]["visitors"]["value"] >= 1
    funnel = [f["value"] for f in data["funnel"]]
    assert funnel[0] >= funnel[1] >= funnel[2] >= 1  # visited >= viewed >= carted
    assert any(p["id"] == str(product.id) for p in data["top_products"])
    assert sum(a["events"] for a in data["activity"]) >= 2
    assert all(0 <= a["weekday"] <= 6 and 0 <= a["hour"] <= 23 for a in data["activity"])
    assert data["catalog"]["live_products"] >= 1 and data["catalog"]["live_vendors"] >= 1
    assert data["kpis"]["orders"]["value"] == sum(d["orders"] for d in data["daily"])
    assert (await client.get(url, params={"days": 0}, headers=admin_headers)).status_code == 422
    assert (await client.get(url)).status_code == 401
