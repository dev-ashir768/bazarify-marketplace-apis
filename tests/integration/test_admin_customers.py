"""Portal customers: list/filter, detail, disable (signs out), staff are never listed."""

import time
import uuid
from decimal import Decimal
from typing import Any

import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.modules.orders.models import Order, OrderStatus, PaymentMethod
from app.modules.users.models import User
from app.modules.users.repository import UserRepository
from tests.integration.test_google_login import _KEY, CLIENT_ID, KID, google_setup  # noqa: F401

API = "/api/v1"


async def signup(client: AsyncClient, tag: str, **extra: Any) -> tuple[str, dict[str, str], dict[str, Any]]:
    email = f"{tag}-{uuid.uuid4().hex[:8]}@example.com"
    creds = {"email": email, "password": "customer-pass-123", **extra}
    assert (await client.post(f"{API}/auth/register", json=creds)).status_code == 201
    tokens = (
        await client.post(f"{API}/auth/login", json={"email": email, "password": creds["password"]})
    ).json()
    return email, {"Authorization": f"Bearer {tokens['access_token']}"}, tokens


async def add_order(
    sessionmaker: Any, user_id: uuid.UUID | None, status: OrderStatus, total: str, phone: str
) -> None:
    async with sessionmaker() as s:
        s.add(
            Order(
                number=f"BZ-T-{uuid.uuid4().hex[:8].upper()}",
                user_id=user_id,
                idempotency_key=uuid.uuid4().hex,
                customer_name="Test",
                customer_phone=phone,
                address_line="House 1, Street 2",
                city="Lahore",
                status=status,
                payment_method=PaymentMethod.COD,
                currency="PKR",
                items_total=Decimal(total),
                delivery_total=Decimal("0"),
                grand_total=Decimal(total),
            )
        )
        await s.commit()


async def user_id(sessionmaker: Any, email: str) -> uuid.UUID:
    async with sessionmaker() as s:
        u = await UserRepository(s).get_by_email(email)
        assert u
        return u.id


async def test_customers_list_detail_and_orders(
    client: AsyncClient, admin_headers: dict[str, str], sessionmaker: Any
) -> None:
    email, _, _ = await signup(client, "cust")
    uid = await user_id(sessionmaker, email)
    phone = "+923001230000"
    async with sessionmaker() as s:
        u = await s.get(User, uid)
        assert u
        u.phone = phone
        await s.commit()
    await add_order(sessionmaker, uid, OrderStatus.DELIVERED, "1000", phone)
    await add_order(sessionmaker, uid, OrderStatus.PLACED, "500", phone)
    await add_order(sessionmaker, uid, OrderStatus.CANCELLED, "9999", phone)  # not counted as spent
    await add_order(sessionmaker, None, OrderStatus.DELIVERED, "300", phone)  # guest, same phone

    r = await client.get(f"{API}/admin/customers", headers=admin_headers, params={"q": email})
    assert r.status_code == 200 and r.json()["total"] == 1
    item = r.json()["items"][0]
    assert item["email"] == email and item["orders_count"] == 2 and Decimal(item["total_spent"]) == 1500
    assert item["has_password"] and item["providers"] == [] and item["last_login_at"]

    d = (await client.get(f"{API}/admin/customers/{uid}", headers=admin_headers)).json()
    assert d["delivered_count"] == 1 and d["cancelled_count"] == 1
    assert d["guest_orders_with_same_phone"] == 1
    assert len(d["recent_orders"]) == 3 and len(d["sessions"]) == 1
    assert d["sessions"][0]["signed_in_at"]


async def test_staff_are_not_customers(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    me = (await client.get(f"{API}/users/profile", headers=admin_headers)).json()
    listed = await client.get(f"{API}/admin/customers", headers=admin_headers, params={"q": me["email"]})
    assert listed.json()["total"] == 0
    assert (await client.get(f"{API}/admin/customers/{me['id']}", headers=admin_headers)).status_code == 404
    patch = await client.patch(
        f"{API}/admin/customers/{me['id']}", headers=admin_headers, json={"is_active": False}
    )
    assert patch.status_code == 404


async def test_filters_and_sorting(
    client: AsyncClient, admin_headers: dict[str, str], sessionmaker: Any
) -> None:
    tag = uuid.uuid4().hex[:6]
    a, _, _ = await signup(client, f"fa{tag}")
    b, _, _ = await signup(client, f"fb{tag}")
    await add_order(
        sessionmaker, await user_id(sessionmaker, b), OrderStatus.DELIVERED, "700", "+923000000001"
    )
    q = {"q": f"@example.com", "limit": 200}  # noqa: F541
    by_spent = (
        await client.get(f"{API}/admin/customers", headers=admin_headers, params={**q, "sort": "spent"})
    ).json()
    emails = [i["email"] for i in by_spent["items"]]
    assert emails.index(b) < emails.index(a)

    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "sub": uuid.uuid4().hex,
        "email": f"g{tag}@example.com",
        "email_verified": True,
        "iat": now,
        "exp": now + 600,
    }
    token = jwt.encode(claims, _KEY, algorithm="RS256", headers={"kid": KID})
    assert (await client.post(f"{API}/auth/google", json={"credential": token})).status_code == 200
    g = (
        await client.get(
            f"{API}/admin/customers", headers=admin_headers, params={"signup": "google", "q": tag}
        )
    ).json()
    assert [i["email"] for i in g["items"]] == [f"g{tag}@example.com"]
    assert g["items"][0]["providers"] == ["google"] and g["items"][0]["has_password"] is False
    pw = (
        await client.get(
            f"{API}/admin/customers", headers=admin_headers, params={"signup": "password", "q": tag}
        )
    ).json()
    assert {i["email"] for i in pw["items"]} == {a, b}


async def test_disable_signs_out_and_is_recorded(
    client: AsyncClient, admin_headers: dict[str, str], sessionmaker: Any
) -> None:
    email, _, tokens = await signup(client, "ban")
    uid = await user_id(sessionmaker, email)
    r = await client.patch(f"{API}/admin/customers/{uid}", headers=admin_headers, json={"is_active": False})
    assert r.status_code == 200 and r.json()["is_active"] is False
    assert (
        await client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    ).status_code == 401
    assert (
        await client.post(f"{API}/auth/login", json={"email": email, "password": "customer-pass-123"})
    ).status_code == 401

    d = (await client.get(f"{API}/admin/customers/{uid}", headers=admin_headers)).json()
    assert d["sessions"] == []
    assert any(h["action"].startswith("PATCH /admin/customers") for h in d["history"])

    back = await client.patch(f"{API}/admin/customers/{uid}", headers=admin_headers, json={"is_active": True})
    assert back.json()["is_active"] is True
    assert (
        await client.post(f"{API}/auth/login", json={"email": email, "password": "customer-pass-123"})
    ).status_code == 200


async def test_sign_out_everywhere(
    client: AsyncClient, admin_headers: dict[str, str], sessionmaker: Any
) -> None:
    email, _, tokens = await signup(client, "so")
    uid = await user_id(sessionmaker, email)
    assert (
        await client.post(f"{API}/admin/customers/{uid}/sign-out", headers=admin_headers)
    ).status_code == 204
    assert (
        await client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    ).status_code == 401


async def test_permissions_are_enforced(client: AsyncClient, sessionmaker: Any) -> None:
    _, headers, _ = await signup(client, "plain")
    assert (await client.get(f"{API}/admin/customers", headers=headers)).status_code == 403
    assert (await client.get(f"{API}/admin/customers")).status_code == 401
    # read-only staff can look but not disable
    async with sessionmaker() as s:
        from app.modules.users.models import Permission, Role

        perm = await s.scalar(select(Permission).where(Permission.code == "customers:read"))
        assert perm
        role = Role(name=f"cs_{uuid.uuid4().hex[:6]}", permissions=[perm])
        s.add(role)
        await s.commit()
        role_name = role.name
    email, _, _ = await signup(client, "agent")
    async with sessionmaker() as s:
        repo = UserRepository(s)
        u, role = await repo.get_by_email(email), await repo.get_role(role_name)
        assert u and role
        u.roles.append(role)
        await s.commit()
    tokens = (
        await client.post(f"{API}/auth/login", json={"email": email, "password": "customer-pass-123"})
    ).json()
    agent = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert (await client.get(f"{API}/admin/customers", headers=agent)).status_code == 200
    someone = (await client.get(f"{API}/admin/customers", headers=agent, params={"limit": 1})).json()["items"]
    if someone:
        r = await client.patch(
            f"{API}/admin/customers/{someone[0]['id']}", headers=agent, json={"is_active": False}
        )
        assert r.status_code == 403


@pytest.mark.parametrize("bad", [{"sort": "nope"}, {"state": "x"}, {"signup": "facebook"}, {"limit": 0}])
async def test_bad_query_params(
    client: AsyncClient, admin_headers: dict[str, str], bad: dict[str, Any]
) -> None:
    assert (await client.get(f"{API}/admin/customers", headers=admin_headers, params=bad)).status_code == 422


async def test_users_page_lists_staff_only(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    shopper, _, _ = await signup(client, "shopper")
    me = (await client.get(f"{API}/users/profile", headers=admin_headers)).json()
    staff = await client.get(
        f"{API}/admin/users", headers=admin_headers, params={"q": "@example.com", "limit": 200}
    )
    emails = {u["email"] for u in staff.json()["items"]}
    assert me["email"] in emails and shopper not in emails
