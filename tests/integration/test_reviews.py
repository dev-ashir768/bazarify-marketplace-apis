"""Phase 6: reviews, ratings, moderation, votes, reports, images, imports."""

import io
import uuid
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from PIL import Image

from app.core.config import get_settings
from app.core.rate_limit import hit
from app.modules.images.storage.local_fs import LocalFSStorage
from tests.conftest import pending_index_ids
from tests.images_helpers import encode, noise_image
from tests.integration.test_catalog import _products_for, _provider, _sync_and_normalize

API = "/api/v1"
GOOD = "Battery lasts two days and the sound is very clear."


@pytest.fixture(autouse=True)
def review_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalFSStorage:
    storage = LocalFSStorage(tmp_path / "reviews")
    for mod in ("app.modules.reviews.service", "app.api.v1.public.reviews"):
        monkeypatch.setattr(f"{mod}.get_review_storage", lambda: storage)
    return storage


async def _user(client: AsyncClient, name: str = "Test Customer") -> dict[str, str]:
    creds = {"email": f"r-{uuid.uuid4().hex[:8]}@example.com", "password": "review-pass-123"}
    assert (await client.post(f"{API}/auth/register", json={**creds, "full_name": name})).status_code == 201
    token = (await client.post(f"{API}/auth/login", json=creds)).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


async def _product(sm: Any, seed: int) -> str:
    pid = await _provider(sm, product_count=1, catalog_seed=seed, id_prefix=f"R{seed}")
    await _sync_and_normalize(sm, pid)
    return str((await _products_for(sm, pid))[0].id)


async def _review(client: AsyncClient, product: str, headers: dict[str, str], **body: Any) -> Any:
    return await client.post(
        f"{API}/products/{product}/reviews", headers=headers, json={"rating": 5, "body": GOOD, **body}
    )


async def test_submit_rate_and_summarize(
    sessionmaker: Any, client: AsyncClient, sent_tasks: list[Any]
) -> None:
    product = await _product(sessionmaker, 950_001)
    alice, bob = await _user(client, "Alice Ahmed"), await _user(client)

    r = await _review(client, product, alice, rating=4, title="  Very   good  ")
    assert r.status_code == 201, r.text
    mine = r.json()
    assert mine["status"] == "approved" and mine["author"] == "Alice A." and mine["title"] == "Very good"
    assert "email" not in str(mine)

    assert (await _review(client, product, alice)).status_code == 409  # one review per customer
    await _review(client, product, bob, rating=2)

    summary = (await client.get(f"{API}/products/{product}/rating")).json()
    assert summary["review_count"] == 2 and summary["rating_avg"] == 3.0
    assert summary["distribution"] == {"5": 0, "4": 1, "3": 0, "2": 1, "1": 0}
    assert 0 < summary["rating_adjusted"]

    listing = (await client.get(f"{API}/products/{product}")).json()
    assert listing["rating_avg"] == 3.0 and listing["review_count"] == 2
    assert product in pending_index_ids()  # queued for search re-index (rating feeds ranking)

    page = (await client.get(f"{API}/products/{product}/reviews", params={"sort": "rating_low"})).json()
    assert [i["rating"] for i in page["items"]] == [2, 4]
    only4 = (await client.get(f"{API}/products/{product}/reviews", params={"rating": 4})).json()
    assert only4["total"] == 1


async def test_auto_flag_and_moderation(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    product = await _product(sessionmaker, 950_002)
    user = await _user(client)
    r = await _review(client, product, user, body="Cheaper at www.example-shop.com, trust me on this")
    review = r.json()
    assert review["status"] == "pending" and "link" in review["moderation_reason"]
    assert (await client.get(f"{API}/products/{product}/reviews")).json()["total"] == 0  # not public yet

    queue = (
        await client.get(f"{API}/admin/reviews", headers=admin_headers, params={"status": "pending"})
    ).json()
    assert review["id"] in {i["id"] for i in queue["items"]}

    ok = await client.post(
        f"{API}/admin/reviews/{review['id']}/moderate", headers=admin_headers, json={"action": "approve"}
    )
    assert ok.status_code == 200 and ok.json()["status"] == "approved"
    assert (await client.get(f"{API}/products/{product}/rating")).json()["review_count"] == 1

    logs = (await client.get(f"{API}/admin/reviews/{review['id']}/logs", headers=admin_headers)).json()
    assert [log["action"] for log in logs] == ["auto_flagged", "approve"]

    # Editing re-runs the checks; a clean edit stays approved, rating change updates the aggregate.
    edited = await client.patch(
        f"{API}/reviews/{review['id']}", headers=user, json={"rating": 1, "body": GOOD}
    )
    assert edited.json()["status"] == "approved" and edited.json()["edited_at"]
    assert (await client.get(f"{API}/products/{product}/rating")).json()["rating_avg"] == 1.0

    customer = await _user(client)
    assert (
        await client.post(
            f"{API}/admin/reviews/{review['id']}/moderate", headers=customer, json={"action": "hide"}
        )
    ).status_code == 403


async def test_votes(sessionmaker: Any, client: AsyncClient) -> None:
    product = await _product(sessionmaker, 950_003)
    author, voter = await _user(client), await _user(client)
    rid = (await _review(client, product, author)).json()["id"]

    v = await client.put(f"{API}/reviews/{rid}/vote", headers=voter, json={"helpful": True})
    assert (v.json()["helpful_count"], v.json()["unhelpful_count"]) == (1, 0)
    v = await client.put(f"{API}/reviews/{rid}/vote", headers=voter, json={"helpful": False})  # change vote
    assert (v.json()["helpful_count"], v.json()["unhelpful_count"]) == (0, 1)
    v = await client.delete(f"{API}/reviews/{rid}/vote", headers=voter)
    assert (v.json()["helpful_count"], v.json()["unhelpful_count"]) == (0, 0)
    assert (
        await client.put(f"{API}/reviews/{rid}/vote", headers=author, json={"helpful": True})
    ).status_code == 403


async def test_reports_requeue_and_uphold(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    product = await _product(sessionmaker, 950_004)
    author = await _user(client)
    rid = (await _review(client, product, author)).json()["id"]
    reporters = [await _user(client) for _ in range(get_settings().reviews_report_threshold)]

    assert (
        await client.post(f"{API}/reviews/{rid}/report", headers=author, json={"reason": "spam"})
    ).status_code == 403
    for i, h in enumerate(reporters):
        r = await client.post(
            f"{API}/reviews/{rid}/report", headers=h, json={"reason": "fake", "comment": f"#{i}"}
        )
        assert r.status_code == 202
    dup = await client.post(f"{API}/reviews/{rid}/report", headers=reporters[0], json={"reason": "spam"})
    assert dup.status_code == 409

    # Threshold reached -> back to moderation and out of the rating.
    assert (await client.get(f"{API}/products/{product}/rating")).json()["review_count"] == 0
    reports = (
        await client.get(f"{API}/admin/review-reports", headers=admin_headers, params={"limit": 200})
    ).json()
    mine = [rep for rep in reports["items"] if rep["review_id"] == rid]
    assert len(mine) == 3

    up = await client.post(
        f"{API}/admin/review-reports/{mine[0]['id']}/resolve",
        headers=admin_headers,
        json={"action": "uphold"},
    )
    assert up.status_code == 200 and up.json()["status"] == "upheld"
    detail = (
        await client.get(f"{API}/admin/reviews", headers=admin_headers, params={"product_id": product})
    ).json()
    assert detail["items"][0]["status"] == "hidden" and detail["items"][0]["open_report_count"] == 0
    # Author can't edit a moderated-away review.
    assert (await client.patch(f"{API}/reviews/{rid}", headers=author, json={"rating": 5})).status_code == 403


async def test_review_images(sessionmaker: Any, client: AsyncClient, review_storage: LocalFSStorage) -> None:
    product = await _product(sessionmaker, 950_005)
    author, other = await _user(client), await _user(client)
    rid = (await _review(client, product, author)).json()["id"]

    photo = noise_image(900, 700)
    exif = photo.getexif()
    exif[0x8825] = {2: (33.0, 41.0, 0.0)}  # GPS info must not survive
    data = encode(photo, "JPEG", exif=exif.tobytes())
    up = await client.post(
        f"{API}/reviews/{rid}/images", headers=author, files={"file": ("p.jpg", data, "image/jpeg")}
    )
    assert up.status_code == 201, up.text
    img = up.json()
    served = await client.get(img["url"])
    assert served.status_code == 200 and served.headers["content-type"] == "image/webp"
    decoded = Image.open(io.BytesIO(served.content))
    assert decoded.format == "WEBP" and not decoded.getexif()

    page = (await client.get(f"{API}/products/{product}/reviews", params={"with_images": True})).json()
    assert page["items"][0]["images"][0]["id"] == img["id"]

    bad = await client.post(
        f"{API}/reviews/{rid}/images", headers=author, files={"file": ("x.jpg", b"not an image")}
    )
    assert bad.status_code == 400
    stranger = await client.post(
        f"{API}/reviews/{rid}/images", headers=other, files={"file": ("p.jpg", data, "image/jpeg")}
    )
    assert stranger.status_code == 403

    # Only the author can remove a photo; it is gone from the page and from storage.
    other_review = (await _review(client, product, other)).json()["id"]
    gone = f"{API}/reviews/{rid}/images/{img['id']}"
    assert (await client.delete(gone, headers=other)).status_code == 403
    assert (
        await client.delete(f"{API}/reviews/{other_review}/images/{img['id']}", headers=other)
    ).status_code == 404
    assert (await client.delete(gone, headers=author)).status_code == 204
    assert (await client.get(img["url"])).status_code == 404
    assert (await client.delete(gone, headers=author)).status_code == 404
    again = await client.post(
        f"{API}/reviews/{rid}/images", headers=author, files={"file": ("p.jpg", data, "image/jpeg")}
    )
    assert again.status_code == 201
    img = again.json()

    # Deleting the review removes it, its images and the stored file.
    assert (await client.delete(f"{API}/reviews/{rid}", headers=author)).status_code == 204
    assert (await client.get(img["url"])).status_code == 404


async def test_authorized_import_with_attribution(
    sessionmaker: Any, client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    product = await _product(sessionmaker, 950_006)
    payload = {
        "product_id": product,
        "source_name": "PartnerReviews",
        "source_url": "https://partner.example/reviews",
        "authorization_reference": "Contract PR-2026-17",
        "reviews": [
            {"external_review_id": "x1", "rating": 5, "body": "Excellent.", "author_display_name": "Sara"},
            {"external_review_id": "x2", "rating": 3, "body": "Okay overall.", "author_display_name": "Omar"},
        ],
    }
    missing_auth = {k: v for k, v in payload.items() if k != "authorization_reference"}
    assert (
        await client.post(f"{API}/admin/reviews/import", headers=admin_headers, json=missing_auth)
    ).status_code == 422

    r = await client.post(f"{API}/admin/reviews/import", headers=admin_headers, json=payload)
    assert r.json() == {"created": 2, "skipped_duplicates": 0}
    again = await client.post(f"{API}/admin/reviews/import", headers=admin_headers, json=payload)
    assert again.json() == {"created": 0, "skipped_duplicates": 2}

    items = (await client.get(f"{API}/products/{product}/reviews")).json()["items"]
    assert {i["author"] for i in items} == {"Sara", "Omar"}
    assert all(i["attribution"]["source_name"] == "PartnerReviews" for i in items)


async def test_require_moderation_policy(
    sessionmaker: Any, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "reviews_require_moderation", True)
    product = await _product(sessionmaker, 950_007)
    r = await _review(client, product, await _user(client))
    assert r.json()["status"] == "pending"


async def test_rate_limit_counter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "rate_limits_enabled", True)
    scope = f"test:{uuid.uuid4().hex}"
    results = [await hit(scope, "user", limit=2, window_s=60) for _ in range(3)]
    assert results == [True, True, False]


async def test_my_review_edit_and_delete(sessionmaker: Any, client: AsyncClient) -> None:
    product = await _product(sessionmaker, 71)
    me, other = await _user(client), await _user(client)
    mine = f"{API}/products/{product}/reviews/mine"

    assert (await client.get(mine, headers=me)).json() is None
    assert (await client.get(mine)).status_code == 401

    created = (await _review(client, product, me, rating=4, title="Solid")).json()
    got = (await client.get(mine, headers=me)).json()
    assert got["id"] == created["id"] and got["rating"] == 4 and got["status"] == "approved"
    assert (await client.get(mine, headers=other)).json() is None  # never someone else's

    patched = await client.patch(
        f"{API}/reviews/{created['id']}", headers=me, json={"rating": 2, "body": GOOD}
    )
    assert patched.status_code == 200 and patched.json()["rating"] == 2
    assert (
        await client.patch(f"{API}/reviews/{created['id']}", headers=other, json={"rating": 1})
    ).status_code == 403

    assert (await client.delete(f"{API}/reviews/{created['id']}", headers=me)).status_code == 204
    assert (await client.get(mine, headers=me)).json() is None
