"""Home page banners: admin upload/edit/schedule/delete, storefront listing, image serving."""

import io
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from PIL import Image

from app.modules.images.storage.local_fs import LocalFSStorage
from tests.images_helpers import encode, jpeg, noise_image

ADMIN = "/api/v1/admin/banners"


@pytest.fixture(autouse=True)
def banner_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalFSStorage:
    storage = LocalFSStorage(tmp_path / "banners")
    for mod in ("app.modules.content.service", "app.api.v1.public.banners"):
        monkeypatch.setattr(f"{mod}.get_banner_storage", lambda: storage)
    return storage


async def _create(
    client: AsyncClient, headers: dict[str, str], data: bytes | None = None, **form: str
) -> dict:
    fields = {"title": "Sale", "alt_text": "Winter sale, 30% off", "placement": "hero", **form}
    r = await client.post(
        ADMIN, headers=headers, data=fields,
        files={"file": ("b.jpg", data or jpeg(1200, 500), "image/jpeg")},
    )  # fmt: skip
    assert r.status_code == 201, r.text
    return r.json()


async def _storefront(client: AsyncClient) -> dict:
    r = await client.get("/api/v1/banners")
    assert r.status_code == 200
    return r.json()


def _ids(items: list[dict]) -> list[str]:
    return [b["id"] for b in items]


async def test_upload_reencodes_and_serves(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    exif = Image.Exif()
    exif[0x010F] = "SecretCam"
    raw = encode(noise_image(3000, 1000), "JPEG", quality=90, exif=exif)
    b = await _create(client, admin_headers, raw, link_url="/search?q=winter")
    assert (b["width"], b["height"]) == (2400, 800)  # fitted to the 2400px box, aspect kept
    assert b["live"] and b["link_url"] == "/search?q=winter"
    assert b["image_url"].startswith(f"/api/v1/banners/images/{b['id']}?v=")

    served = await client.get(b["image_url"])
    assert served.status_code == 200 and served.headers["content-type"] == "image/webp"
    assert "immutable" in served.headers["cache-control"]
    img = Image.open(io.BytesIO(served.content))
    assert img.format == "WEBP" and not img.getexif()  # metadata stripped

    assert b["id"] in _ids((await _storefront(client))["hero"])


async def test_rejects_bad_uploads(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    base = {"title": "x", "alt_text": "x", "placement": "hero"}

    async def post(data: bytes, **extra: str) -> int:
        r = await client.post(
            ADMIN, headers=admin_headers, data={**base, **extra}, files={"file": ("f", data, "image/jpeg")}
        )
        return r.status_code

    assert await post(b"not an image") == 400
    assert await post(jpeg(400, 300)) == 400  # too small for a banner
    assert await post(jpeg(1200, 500), link_url="javascript:alert(1)") == 400
    assert await post(jpeg(1200, 500), link_url="//evil.example") == 400
    now = datetime.now(UTC)
    assert (
        await post(jpeg(1200, 500), starts_at=now.isoformat(), ends_at=(now - timedelta(hours=1)).isoformat())
        == 400
    )


async def test_storefront_filters_and_orders(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    now = datetime.now(UTC)
    second = await _create(client, admin_headers, placement="side_top", sort_order="2")
    first = await _create(client, admin_headers, placement="side_top", sort_order="1")
    hidden = await _create(client, admin_headers, placement="side_top", is_active="false")
    future = await _create(
        client, admin_headers, placement="side_top", starts_at=(now + timedelta(days=1)).isoformat()
    )
    expired = await _create(
        client, admin_headers, placement="side_top", ends_at=(now - timedelta(minutes=1)).isoformat()
    )
    assert not hidden["live"] and not future["live"] and not expired["live"]

    side = _ids((await _storefront(client))["side_top"])
    assert side.index(first["id"]) < side.index(second["id"])
    assert not {hidden["id"], future["id"], expired["id"]} & set(side)

    # Admin list shows everything, including what the storefront hides.
    listed = (await client.get(ADMIN, headers=admin_headers, params={"placement": "side_top"})).json()
    assert {hidden["id"], future["id"], expired["id"]} <= set(_ids(listed))
    public = (await _storefront(client))["side_top"][0]
    assert set(public) == {"id", "alt_text", "link_url", "image_url", "width", "height"}


async def test_edit_replace_delete(
    client: AsyncClient, admin_headers: dict[str, str], banner_storage: LocalFSStorage
) -> None:
    b = await _create(client, admin_headers, jpeg(1200, 500, seed=uuid.uuid4().int % 10_000))
    r = await client.patch(
        f"{ADMIN}/{b['id']}", headers=admin_headers,
        json={"is_active": False, "placement": "side_bottom", "link_url": None},
    )  # fmt: skip
    assert r.status_code == 200
    assert r.json()["placement"] == "side_bottom" and not r.json()["live"] and r.json()["link_url"] is None
    assert b["id"] not in [b["id"] for group in (await _storefront(client)).values() for b in group]

    bad = await client.patch(f"{ADMIN}/{b['id']}", headers=admin_headers, json={"link_url": "data:x"})
    assert bad.status_code == 422

    old_key = b["image_url"].split("?v=")[1]
    r = await client.put(
        f"{ADMIN}/{b['id']}/image", headers=admin_headers,
        files={"file": ("n.jpg", jpeg(1600, 600, seed=uuid.uuid4().int % 10_000), "image/jpeg")},
    )  # fmt: skip
    assert r.status_code == 200 and r.json()["image_url"].split("?v=")[1] != old_key
    assert len(list(banner_storage.root.rglob("*.webp"))) == 1  # old file cleaned up

    assert (await client.delete(f"{ADMIN}/{b['id']}", headers=admin_headers)).status_code == 204
    assert (await client.get(b["image_url"])).status_code == 404
    assert not list(banner_storage.root.rglob("*.webp"))
    assert (await client.delete(f"{ADMIN}/{b['id']}", headers=admin_headers)).status_code == 404


async def test_requires_permission(client: AsyncClient) -> None:
    assert (await client.get(ADMIN)).status_code == 401
    creds = {"email": f"c-{uuid.uuid4().hex[:8]}@example.com", "password": "customer-pass-123"}
    await client.post("/api/v1/auth/register", json=creds)
    token = (await client.post("/api/v1/auth/login", json=creds)).json()["access_token"]
    customer = {"Authorization": f"Bearer {token}"}
    assert (await client.get(ADMIN, headers=customer)).status_code == 403
    r = await client.post(
        ADMIN, headers=customer, data={"title": "x", "alt_text": "x", "placement": "hero"},
        files={"file": ("b.jpg", jpeg(1200, 500), "image/jpeg")},
    )  # fmt: skip
    assert r.status_code == 403
