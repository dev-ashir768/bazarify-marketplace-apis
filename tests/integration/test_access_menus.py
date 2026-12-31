"""super_admin, custom roles (admin, pm, ...), no-escalation rules, backend-driven menus."""

import uuid
from typing import Any

from httpx import AsyncClient

API = "/api/v1"


async def _user(client: AsyncClient, sa: dict[str, str], roles: list[str]) -> tuple[str, dict[str, str]]:
    creds = {"email": f"u-{uuid.uuid4().hex[:8]}@example.com", "password": "user-password-123"}
    uid = (await client.post(f"{API}/auth/register", json=creds)).json()["id"]
    r = await client.patch(f"{API}/admin/users/{uid}", headers=sa, json={"roles": roles})
    assert r.status_code == 200, r.text
    token = (await client.post(f"{API}/auth/login", json=creds)).json()["access_token"]
    return uid, {"Authorization": f"Bearer {token}"}


async def _role(client: AsyncClient, h: dict[str, str], perms: list[str]) -> tuple[int, str]:
    name = f"r_{uuid.uuid4().hex[:8]}"
    r = await client.post(f"{API}/admin/roles", headers=h, json={"name": name, "permission_codes": perms})
    return r.status_code, name


def _keys(tree: list[dict[str, Any]]) -> set[str]:
    return {n["key"] for n in tree} | {k for n in tree for k in _keys(n["children"])}


async def test_super_admin_sees_everything(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    me = (await client.get(f"{API}/admin/me", headers=admin_headers)).json()
    assert me["is_super_admin"] and {"roles:manage", "menus:manage", "orders:manage"} <= set(
        me["permissions"]
    )
    keys = _keys(me["menus"])
    assert {
        "dashboard",
        "catalog",
        "catalog.products",
        "access.roles",
        "access.menus",
        "system.backups",
    } <= keys
    catalog = next(n for n in me["menus"] if n["key"] == "catalog")
    assert [c["key"] for c in catalog["children"]][:2] == ["catalog.products", "catalog.categories"]


async def test_pm_role_gets_only_its_menus(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    status, pm = await _role(client, admin_headers, ["orders:read", "catalog:read"])
    assert status == 201
    _, pm_h = await _user(client, admin_headers, ["customer", pm])
    me = (await client.get(f"{API}/admin/me", headers=pm_h)).json()
    assert not me["is_super_admin"] and me["permissions"] == ["catalog:read", "orders:read"]
    keys = _keys(me["menus"])
    assert {"orders", "catalog", "catalog.products", "ranking.rules"} <= keys
    assert not keys & {"dashboard", "catalog.matches", "catalog.images", "access", "system", "providers"}
    # Menus are only presentation; the API itself still refuses.
    assert (await client.get(f"{API}/admin/roles", headers=pm_h)).status_code == 403

    _, customer_h = await _user(client, admin_headers, ["customer"])
    assert (await client.get(f"{API}/admin/me", headers=customer_h)).status_code == 403


async def test_no_privilege_escalation(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    _, lead = await _role(
        client, admin_headers, ["roles:manage", "users:manage", "orders:read", "orders:manage"]
    )
    lead_id, lead_h = await _user(client, admin_headers, [lead])

    ok, small = await _role(client, lead_h, ["orders:read"])
    assert ok == 201
    assert (await _role(client, lead_h, ["catalog:manage"]))[0] == 403  # doesn't have it
    assert (await _role(client, lead_h, []))[0] == 201

    _, bigger = await _role(client, admin_headers, ["catalog:read"])
    staff_id, _ = await _user(client, admin_headers, ["customer"])
    assert (
        await client.patch(
            f"{API}/admin/users/{staff_id}", headers=lead_h, json={"roles": ["customer", small]}
        )
    ).status_code == 200
    for roles in (["customer", bigger], ["customer", "super_admin"]):
        r = await client.patch(f"{API}/admin/users/{staff_id}", headers=lead_h, json={"roles": roles})
        assert r.status_code == 403, roles
    # Can't give themselves more either.
    r = await client.patch(f"{API}/admin/users/{lead_id}", headers=lead_h, json={"roles": [lead, bigger]})
    assert r.status_code == 403

    roles = {r["name"]: r for r in (await client.get(f"{API}/admin/roles", headers=lead_h)).json()}
    bigger_id = roles[bigger]["id"]
    assert (
        await client.put(
            f"{API}/admin/roles/{bigger_id}/permissions", headers=lead_h, json={"permission_codes": []}
        )
    ).status_code == 403  # role holds permissions the lead doesn't have
    sa_id = roles["super_admin"]["id"]
    assert (await client.delete(f"{API}/admin/roles/{sa_id}", headers=admin_headers)).status_code == 400
    me_id = (await client.get(f"{API}/users/profile", headers=admin_headers)).json()["id"]
    assert (
        await client.patch(f"{API}/admin/users/{me_id}", headers=lead_h, json={"is_active": False})
    ).status_code == 403  # only a super admin can touch a super admin


async def test_super_admin_manages_roles(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    _, name = await _role(client, admin_headers, ["orders:read"])
    roles = {r["name"]: r for r in (await client.get(f"{API}/admin/roles", headers=admin_headers)).json()}
    rid = roles[name]["id"]
    renamed = f"pm_{uuid.uuid4().hex[:6]}"
    r = await client.patch(
        f"{API}/admin/roles/{rid}",
        headers=admin_headers,
        json={"name": renamed, "permission_codes": ["orders:read", "orders:manage"]},
    )
    assert r.status_code == 200 and r.json()["name"] == renamed
    assert sorted(p["code"] for p in r.json()["permissions"]) == ["orders:manage", "orders:read"]
    _, h = await _user(client, admin_headers, [renamed])
    assert (await client.get(f"{API}/admin/orders", headers=h)).status_code == 200
    assert (await client.delete(f"{API}/admin/roles/{rid}", headers=admin_headers)).status_code == 204
    assert (await client.get(f"{API}/admin/orders", headers=h)).status_code == 403  # lost with the role

    assert (await _role(client, admin_headers, ["nope:nothing"]))[0] == 400
    r = await client.post(f"{API}/admin/roles", headers=admin_headers, json={"name": "super_admin"})
    assert r.status_code == 400
    me_id = (await client.get(f"{API}/users/profile", headers=admin_headers)).json()["id"]
    r = await client.patch(f"{API}/admin/users/{me_id}", headers=admin_headers, json={"roles": ["customer"]})
    assert r.status_code == 400  # can't drop own super admin


async def test_menu_editor(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    h, sfx = admin_headers, uuid.uuid4().hex[:6]
    group = (
        await client.post(
            f"{API}/admin/menus",
            headers=h,
            json={"key": f"g{sfx}", "title": "Marketing", "icon": "megaphone"},
        )
    ).json()
    child = await client.post(
        f"{API}/admin/menus",
        headers=h,
        json={"key": f"g{sfx}.coupons", "title": "Coupons", "path": "/marketing/coupons",
              "permission_code": "orders:manage", "parent_id": group["id"], "sort_order": 5},
    )  # fmt: skip
    assert child.status_code == 201
    child_id = child.json()["id"]
    grandchild = await client.post(
        f"{API}/admin/menus",
        headers=h,
        json={
            "key": f"g{sfx}.coupons.new",
            "title": "New coupon",
            "path": "/marketing/coupons/new",
            "parent_id": child_id,
        },
    )
    gc_id = grandchild.json()["id"]

    tree = (await client.get(f"{API}/admin/menus", headers=h)).json()
    node = next(n for n in tree if n["key"] == f"g{sfx}")
    assert node["children"][0]["key"] == f"g{sfx}.coupons"
    assert node["children"][0]["children"][0]["key"] == f"g{sfx}.coupons.new"

    # Validation: duplicate key, unknown permission, cycles.
    dup = await client.post(f"{API}/admin/menus", headers=h, json={"key": f"g{sfx}", "title": "x"})
    assert dup.status_code == 409
    bad = await client.post(
        f"{API}/admin/menus", headers=h, json={"key": f"x{sfx}", "title": "x", "permission_code": "no:pe"}
    )
    assert bad.status_code == 400
    cycle = await client.patch(f"{API}/admin/menus/{group['id']}", headers=h, json={"parent_id": gc_id})
    assert cycle.status_code == 400

    # Visibility: a PM without orders:manage sees no Marketing group (its only child is hidden).
    _, pm = await _role(client, h, ["orders:read"])
    _, pm_h = await _user(client, h, [pm])
    assert f"g{sfx}" not in _keys((await client.get(f"{API}/admin/me", headers=pm_h)).json()["menus"])
    await client.patch(f"{API}/admin/menus/{child_id}", headers=h, json={"permission_code": "orders:read"})
    assert f"g{sfx}.coupons.new" in _keys((await client.get(f"{API}/admin/me", headers=pm_h)).json()["menus"])
    await client.patch(f"{API}/admin/menus/{child_id}", headers=h, json={"is_active": False})
    assert f"g{sfx}" not in _keys((await client.get(f"{API}/admin/me", headers=pm_h)).json()["menus"])

    # Drag-and-drop save: move grandchild to the top level.
    r = await client.put(
        f"{API}/admin/menus/order", headers=h, json=[{"id": gc_id, "parent_id": None, "sort_order": 1}]
    )
    assert r.status_code == 204
    top = {n["key"] for n in (await client.get(f"{API}/admin/menus", headers=h)).json()}
    assert f"g{sfx}.coupons.new" in top

    assert (await client.delete(f"{API}/admin/menus/{group['id']}", headers=h)).status_code == 204
    keys = _keys((await client.get(f"{API}/admin/menus", headers=h)).json())
    assert f"g{sfx}" not in keys and f"g{sfx}.coupons" not in keys  # subtree removed
    await client.delete(f"{API}/admin/menus/{gc_id}", headers=h)
    assert (await client.get(f"{API}/admin/menus", headers=pm_h)).status_code == 403


async def test_staff_invite_sets_password_and_signs_in(
    client: AsyncClient, admin_headers: dict[str, str], sessionmaker: Any, sent_tasks: list[Any]
) -> None:
    import re

    from sqlalchemy import select

    from app.modules.notifications.models import Notification

    _, pm = await _role(client, admin_headers, ["orders:read"])
    email = f"staff-{uuid.uuid4().hex[:6]}@example.com"
    r = await client.post(
        f"{API}/admin/users",
        headers=admin_headers,
        json={"email": email, "full_name": "Sara PM", "roles": [pm]},
    )
    assert r.status_code == 201, r.text
    assert r.json()["roles"] == [pm]
    assert any(n.endswith("send_pending") for n, *_ in sent_tasks)  # email kicked

    async with sessionmaker() as s:
        n = await s.scalar(select(Notification).where(Notification.to_address == email))
    assert n is not None and n.template == "staff_invite" and "Sara" in (n.body_text or "")
    token = re.search(r"reset-password\?token=([\w-]+)", n.body_text or "").group(1)  # type: ignore[union-attr]
    assert "/reset-password?token=" in n.body_text and pm in n.body_text  # type: ignore[operator]

    assert (
        await client.post(
            f"{API}/auth/reset-password", json={"token": token, "new_password": "staff-pass-123"}
        )
    ).status_code == 204
    login = await client.post(f"{API}/auth/login", json={"email": email, "password": "staff-pass-123"})
    me = await client.get(
        f"{API}/admin/me", headers={"Authorization": f"Bearer {login.json()['access_token']}"}
    )
    assert me.status_code == 200 and me.json()["permissions"] == ["orders:read"]

    dup = await client.post(f"{API}/admin/users", headers=admin_headers, json={"email": email, "roles": [pm]})
    assert dup.status_code == 409
    resend = await client.post(f"{API}/admin/users/{r.json()['id']}/invite", headers=admin_headers)
    assert resend.status_code == 202

    # A lead without roles:manage can't invite; one with it can't hand out more than it has.
    _, viewer = await _role(client, admin_headers, ["users:manage"])
    _, viewer_h = await _user(client, admin_headers, [viewer])
    body = {"email": f"x-{uuid.uuid4().hex[:6]}@example.com", "roles": [pm]}
    assert (await client.post(f"{API}/admin/users", headers=viewer_h, json=body)).status_code == 403
    _, lead = await _role(client, admin_headers, ["users:manage", "roles:manage"])
    _, lead_h = await _user(client, admin_headers, [lead])
    assert (
        await client.post(f"{API}/admin/users", headers=lead_h, json=body)
    ).status_code == 403  # pm has orders:read

    # Test is_active filter on users list
    # Create some test users with different statuses
    await _user(client, admin_headers, [viewer], is_active=False)
    await _user(client, admin_headers, [viewer], is_active=True)

    # Test listing all users (no filter)
    response = await client.get(f"{API}/admin/users", headers=admin_headers)
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data["items"], list)
    assert data["total"] >= 2  # Should include at least our test users

    # Test filtering by is_active=True
    response = await client.get(f"{API}/admin/users?is_active=true", headers=admin_headers)
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data["items"], list)
    assert all(user["is_active"] for user in data["items"])

    # Test filtering by is_active=False
    response = await client.get(f"{API}/admin/users?is_active=false", headers=admin_headers)
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data["items"], list)
    assert all(not user["is_active"] for user in data["items"])
    body["roles"] = ["super_admin"]
    assert (await client.post(f"{API}/admin/users", headers=lead_h, json=body)).status_code == 403
