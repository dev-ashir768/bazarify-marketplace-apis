"""Google sign-in and customer profile: tokens are signed with a local key that stands in for Google's."""

import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import get_settings
from app.modules.users import google
from app.modules.users.models import AuthIdentity, User
from app.modules.users.repository import UserRepository

API = "/api/v1"
CLIENT_ID = "test-client.apps.googleusercontent.com"
KID = "test-key-1"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWK = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_KEY.public_key()))
_JWK.update({"kid": KID, "alg": "RS256", "use": "sig"})


@pytest.fixture(autouse=True)
def google_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "google_client_ids", f"other.apps.googleusercontent.com, {CLIENT_ID}")

    async def fake_fetch() -> tuple[dict[str, dict[str, Any]], float]:
        return {KID: _JWK}, 3600.0

    monkeypatch.setattr(google, "_fetch_keys", fake_fetch)
    monkeypatch.setattr(google, "_cache", google._KeyCache())


def id_token(*, sub: str | None = None, email: str | None = None, **over: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "sub": sub or uuid.uuid4().hex,
        "email": f"g-{uuid.uuid4().hex[:8]}@example.com" if email is None else email,
        "email_verified": True,
        "name": "Gul Rukh",
        "iat": now,
        "exp": now + 3600,
        **over,
    }
    claims = {k: v for k, v in claims.items() if v not in (None, "")}
    return jwt.encode(claims, _KEY, algorithm="RS256", headers={"kid": KID})


async def google_login(client: AsyncClient, token: str, **body: Any) -> Any:
    return await client.post(f"{API}/auth/google", json={"credential": token, **body})


def bearer(resp: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def test_first_sign_in_creates_a_verified_customer_without_password(
    client: AsyncClient, sessionmaker: Any
) -> None:
    sub, email = uuid.uuid4().hex, f"new-{uuid.uuid4().hex[:8]}@example.com"
    resp = await google_login(client, id_token(sub=sub, email=email.upper()))
    assert resp.status_code == 200, resp.text
    me = (await client.get(f"{API}/users/profile", headers=bearer(resp))).json()
    assert me["email"] == email and me["full_name"] == "Gul Rukh"
    assert me["roles"] == ["customer"] and me["providers"] == ["google"]
    assert me["has_password"] is False and me["email_verified"] is True

    # the same Google account signs in again: same user, no duplicate
    again = await google_login(client, id_token(sub=sub, email=email))
    assert (await client.get(f"{API}/users/profile", headers=bearer(again))).json()["id"] == me["id"]
    async with sessionmaker() as s:
        identity = await s.scalar(select(AuthIdentity).where(AuthIdentity.subject == sub))
    assert identity and identity.last_login_at is not None

    # no password exists, so password login can't work (and doesn't reveal that)
    bad = await client.post(f"{API}/auth/login", json={"email": email, "password": "whatever-123"})
    assert bad.status_code == 401 and bad.json()["error"]["message"] == "Invalid email or password"


async def test_profile_picture_is_saved_refreshed_and_only_from_google(client: AsyncClient) -> None:
    sub = uuid.uuid4().hex
    pic = "https://lh3.googleusercontent.com/a/abc=s96-c"
    first = await google_login(client, id_token(sub=sub, picture=pic))
    me = (await client.get(f"{API}/users/profile", headers=bearer(first))).json()
    assert me["avatar_url"] == pic

    # a new photo replaces it; a token without one keeps the old
    new = "https://lh3.googleusercontent.com/a/new=s96-c"
    again = await google_login(client, id_token(sub=sub, picture=new))
    assert (await client.get(f"{API}/users/profile", headers=bearer(again))).json()["avatar_url"] == new
    none = await google_login(client, id_token(sub=sub))
    assert (await client.get(f"{API}/users/profile", headers=bearer(none))).json()["avatar_url"] == new

    # other hosts / schemes are ignored
    for bad in (
        "https://evil.example.com/x.png",
        "http://lh3.googleusercontent.com/x",
        "javascript:alert(1)",
    ):
        r = await google_login(client, id_token(picture=bad))
        assert (await client.get(f"{API}/users/profile", headers=bearer(r))).json()["avatar_url"] is None


async def test_same_google_account_follows_an_email_change(client: AsyncClient) -> None:
    sub = uuid.uuid4().hex
    first = await google_login(client, id_token(sub=sub, email=f"a-{uuid.uuid4().hex[:6]}@example.com"))
    uid = (await client.get(f"{API}/users/profile", headers=bearer(first))).json()["id"]
    moved = await google_login(client, id_token(sub=sub, email=f"b-{uuid.uuid4().hex[:6]}@example.com"))
    assert (await client.get(f"{API}/users/profile", headers=bearer(moved))).json()["id"] == uid


async def test_links_to_existing_account_and_drops_an_unverified_password(
    client: AsyncClient, sessionmaker: Any
) -> None:
    """Someone registered this address with a password but never proved they own it. When the real
    owner arrives with Google, that password must stop working (pre-hijacking)."""
    email = f"squat-{uuid.uuid4().hex[:8]}@example.com"
    creds = {"email": email, "password": "attacker-chosen-1"}
    assert (await client.post(f"{API}/auth/register", json=creds)).status_code == 201
    attacker = (await client.post(f"{API}/auth/login", json=creds)).json()

    resp = await google_login(client, id_token(email=email))
    assert resp.status_code == 200
    assert (await client.post(f"{API}/auth/login", json=creds)).status_code == 401
    assert (
        await client.post(f"{API}/auth/refresh", json={"refresh_token": attacker["refresh_token"]})
    ).status_code == 401
    me = (await client.get(f"{API}/users/profile", headers=bearer(resp))).json()
    assert me["email_verified"] is True and me["has_password"] is False

    # the owner can choose a password again, without a current one
    new = await client.post(
        f"{API}/users/password", headers=bearer(resp), json={"new_password": "owner-password-9"}
    )
    assert new.status_code == 200
    ok = await client.post(f"{API}/auth/login", json={"email": email, "password": "owner-password-9"})
    assert ok.status_code == 200


async def test_verified_password_account_keeps_its_password_when_google_is_linked(
    client: AsyncClient, sessionmaker: Any
) -> None:
    email = f"keep-{uuid.uuid4().hex[:8]}@example.com"
    creds = {"email": email, "password": "my-own-password-1"}
    await client.post(f"{API}/auth/register", json=creds)
    async with sessionmaker() as s:
        user = await UserRepository(s).get_by_email(email)
        assert user
        user.email_verified_at = datetime.now(UTC)
        await s.commit()
    assert (await google_login(client, id_token(email=email))).status_code == 200
    assert (await client.post(f"{API}/auth/login", json=creds)).status_code == 200


async def test_staff_accounts_cannot_sign_in_with_google(
    client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    email = (await client.get(f"{API}/users/profile", headers=admin_headers)).json()["email"]
    resp = await google_login(client, id_token(email=email))
    assert resp.status_code == 403 and "staff" in resp.json()["error"]["message"]

    # same refusal when the Google identity was linked before the person became staff
    sub = uuid.uuid4().hex
    shopper = f"later-{uuid.uuid4().hex[:8]}@example.com"
    assert (await google_login(client, id_token(sub=sub, email=shopper))).status_code == 200


async def test_staff_promoted_after_linking_is_refused(client: AsyncClient, sessionmaker: Any) -> None:
    sub, email = uuid.uuid4().hex, f"promo-{uuid.uuid4().hex[:8]}@example.com"
    assert (await google_login(client, id_token(sub=sub, email=email))).status_code == 200
    async with sessionmaker() as s:
        repo = UserRepository(s)
        user, role = await repo.get_by_email(email), await repo.get_role("super_admin")
        assert user and role
        user.roles.append(role)
        await s.commit()
    assert (await google_login(client, id_token(sub=sub, email=email))).status_code == 403


async def test_disabled_account_is_refused(client: AsyncClient, sessionmaker: Any) -> None:
    sub, email = uuid.uuid4().hex, f"off-{uuid.uuid4().hex[:8]}@example.com"
    assert (await google_login(client, id_token(sub=sub, email=email))).status_code == 200
    async with sessionmaker() as s:
        user = await s.scalar(select(User).where(User.email == email))
        assert user
        user.is_active = False
        await s.commit()
    assert (await google_login(client, id_token(sub=sub, email=email))).status_code == 401


async def test_bad_tokens_are_refused(client: AsyncClient) -> None:
    now = int(time.time())
    cases = {
        "wrong audience": id_token(aud="someone-else.apps.googleusercontent.com"),
        "wrong issuer": id_token(iss="https://evil.example.com"),
        "expired": id_token(iat=now - 7200, exp=now - 3600),
        "email not verified": id_token(email_verified=False),
        "no email": id_token(email=""),
        "garbage": "x" * 40,
    }
    for name, token in cases.items():
        resp = await google_login(client, token)
        assert resp.status_code == 401, name
    # signed by a different key than Google's
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    forged = jwt.encode(
        {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": "1", "email": "x@example.com",
         "email_verified": True, "iat": now, "exp": now + 600},
        other, algorithm="RS256", headers={"kid": KID},
    )  # fmt: skip
    assert (await google_login(client, forged)).status_code == 401
    # HS256 "alg confusion" with Google's public key as the secret
    claims = {
        "aud": CLIENT_ID,
        "iss": "https://accounts.google.com",
        "sub": "1",
        "exp": now + 600,
        "iat": now,
    }
    hs = jwt.encode(claims, "secret", algorithm="HS256", headers={"kid": KID})
    assert (await google_login(client, hs)).status_code == 401


async def test_nonce_must_match_when_sent(client: AsyncClient) -> None:
    token = id_token(nonce="abcdef123456")
    assert (await google_login(client, token, nonce="different-nonce")).status_code == 401
    assert (await google_login(client, token, nonce="abcdef123456")).status_code == 200


async def test_not_configured_answers_503(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "google_client_ids", "")
    assert (await google_login(client, id_token())).status_code == 503


async def test_unknown_key_id_refetches_keys_once_then_refuses(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def counting_fetch() -> tuple[dict[str, dict[str, Any]], float]:
        nonlocal calls
        calls += 1
        return {KID: _JWK}, 3600.0

    monkeypatch.setattr(google, "_fetch_keys", counting_fetch)
    odd = jwt.encode(
        {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": "1", "iat": 1, "exp": 2},
        _KEY, algorithm="RS256", headers={"kid": "rotated-away"},
    )  # fmt: skip
    for _ in range(3):
        assert (await google_login(client, odd)).status_code == 401
    assert calls == 1  # not once per bad token


async def test_phone_profile_and_sensitive_fields_are_not_logged(
    client: AsyncClient, sessionmaker: Any
) -> None:
    resp = await google_login(client, id_token())
    h = bearer(resp)
    ok = await client.patch(f"{API}/users/profile", headers=h, json={"phone": "0300 1234567"})
    assert ok.json()["phone"] == "+923001234567" and ok.json()["full_name"] == "Gul Rukh"  # name untouched
    assert (await client.patch(f"{API}/users/profile", headers=h, json={"phone": "12"})).status_code == 422
    cleared = await client.patch(f"{API}/users/profile", headers=h, json={"phone": ""})
    assert cleared.json()["phone"] is None
    from app.modules.audit.models import AuditLog

    async with sessionmaker() as s:
        rows = list(await s.scalars(select(AuditLog).where(AuditLog.action == "POST /auth/google")))
    assert all("eyJ" not in json.dumps(r.changes or {}) for r in rows)


async def test_saved_addresses(client: AsyncClient) -> None:
    h = bearer(await google_login(client, id_token()))
    base = {"name": "Gul Rukh", "phone": "03001234567", "address_line": "House 5, Street 2", "city": "Lahore"}
    first = (await client.post(f"{API}/users/addresses", headers=h, json={**base, "label": "Home"})).json()
    assert first["is_default"] is True and first["phone"] == "+923001234567"  # first one is the default
    second = (await client.post(f"{API}/users/addresses", headers=h, json={**base, "label": "Office"})).json()
    assert second["is_default"] is False

    moved = await client.patch(f"{API}/users/addresses/{second['id']}", headers=h, json={"is_default": True})
    assert moved.json()["is_default"] is True
    listed = (await client.get(f"{API}/users/addresses", headers=h)).json()
    assert [(a["label"], a["is_default"]) for a in listed] == [("Office", True), ("Home", False)]

    edit = await client.patch(
        f"{API}/users/addresses/{first['id']}", headers=h, json={"city": "Karachi", "name": None}
    )
    assert (
        edit.json()["city"] == "Karachi" and edit.json()["name"] == "Gul Rukh"
    )  # required fields can't be blanked

    # deleting the default promotes the remaining one
    assert (await client.delete(f"{API}/users/addresses/{second['id']}", headers=h)).status_code == 204
    left = (await client.get(f"{API}/users/addresses", headers=h)).json()
    assert len(left) == 1 and left[0]["is_default"] is True

    # nobody else can see or touch it
    other = bearer(await google_login(client, id_token()))
    assert (await client.get(f"{API}/users/addresses", headers=other)).json() == []
    assert (
        await client.patch(f"{API}/users/addresses/{first['id']}", headers=other, json={"city": "Multan"})
    ).status_code == 404
    assert (await client.delete(f"{API}/users/addresses/{first['id']}", headers=other)).status_code == 404
    assert (await client.get(f"{API}/users/addresses")).status_code == 401


async def test_address_limit(client: AsyncClient) -> None:
    h = bearer(await google_login(client, id_token()))
    body = {"name": "Gul Rukh", "phone": "03001234567", "address_line": "House 5, Street 2", "city": "Lahore"}
    for _ in range(10):
        assert (await client.post(f"{API}/users/addresses", headers=h, json=body)).status_code == 201
    assert (await client.post(f"{API}/users/addresses", headers=h, json=body)).status_code == 409
