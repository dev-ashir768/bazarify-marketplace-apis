import io
import uuid
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import get_settings
from app.modules.audit.models import AuditLog
from app.modules.images.schemas import media_url

API = "/api/v1"
NAME = "daily/20261203T023000Z"


@pytest.fixture
def backups_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(get_settings(), "backups_dir", str(tmp_path))
    folder = tmp_path / NAME
    folder.mkdir(parents=True)
    (folder / "db.dump").write_bytes(b"PGDMP fake dump")
    (folder / "review-images.tgz").write_bytes(b"fake tgz")
    (folder / "SHA256SUMS").write_text("x  db.dump\n")
    (tmp_path / "daily" / "20261202T023000Z").mkdir()  # incomplete backup: must not be listed
    return tmp_path


async def test_list_request_and_one_time_download(
    client: AsyncClient, admin_headers: dict[str, str], backups_dir: Path, sessionmaker: Any
) -> None:
    listed = (await client.get(f"{API}/admin/backups", headers=admin_headers)).json()
    assert [b["name"] for b in listed["backups"]] == [NAME] and listed["pending_requests"] == 0

    now = await client.post(f"{API}/admin/backups", headers=admin_headers)
    assert now.status_code == 202 and len(list((backups_dir / ".requests").glob("*.req"))) == 1

    link = (
        await client.post(f"{API}/admin/backups/download-link", headers=admin_headers, json={"name": NAME})
    ).json()
    url = link["url"].removeprefix(API)
    first = await client.get(f"{API}{url}")  # no Authorization header: a plain browser click
    assert first.status_code == 200 and first.headers["content-type"] == "application/zip"
    assert "bazarify-backup-daily-20261203T023000Z.zip" in first.headers["content-disposition"]
    names = set(zipfile.ZipFile(io.BytesIO(first.content)).namelist())
    assert names == {"db.dump", "review-images.tgz", "SHA256SUMS", "README.txt"}

    again = await client.get(f"{API}{url}")
    assert again.status_code == 401  # single use

    async with sessionmaker() as s:
        row = await s.scalar(select(AuditLog).where(AuditLog.action == "DOWNLOAD /backups/{name}"))
    assert row is not None and row.actor_email and row.changes["backup"] == NAME


async def test_download_links_are_guarded(
    client: AsyncClient, admin_headers: dict[str, str], backups_dir: Path
) -> None:
    for bad in ("../../etc/passwd", "daily/../../x", "/etc", "daily/20261202T023000Z"):
        r = await client.post(f"{API}/admin/backups/download-link", headers=admin_headers, json={"name": bad})
        assert r.status_code == 404, bad

    s = get_settings()
    expired = jwt.encode(
        {"type": "backup_download", "sub": NAME, "uid": str(uuid.uuid4()), "jti": "x",
         "exp": datetime.now(UTC) - timedelta(minutes=1)},
        s.secret_key.get_secret_value(), algorithm=s.jwt_algorithm,
    )  # fmt: skip
    assert (await client.get(f"{API}/backups/download", params={"token": expired})).status_code == 401
    forged = jwt.encode(
        {"type": "backup_download", "sub": NAME, "uid": str(uuid.uuid4()), "jti": "y"}, "wrong-key"
    )
    assert (await client.get(f"{API}/backups/download", params={"token": forged})).status_code == 401
    access_token = admin_headers["Authorization"].split()[1]  # a login token is not a download link
    assert (await client.get(f"{API}/backups/download", params={"token": access_token})).status_code == 401

    customer = {"email": f"bk-{uuid.uuid4().hex[:6]}@example.com", "password": "customer-pass-1"}
    await client.post(f"{API}/auth/register", json=customer)
    token = (await client.post(f"{API}/auth/login", json=customer)).json()["access_token"]
    assert (
        await client.get(f"{API}/admin/backups", headers={"Authorization": f"Bearer {token}"})
    ).status_code == 403


def test_public_urls_are_absolute_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    image = uuid.uuid4()
    assert media_url(image, "medium") == f"/api/v1/media/{image}/medium"  # dev: relative
    monkeypatch.setattr(get_settings(), "public_api_url", "https://api.bazarify.app/")
    assert media_url(image, "medium") == f"https://api.bazarify.app/api/v1/media/{image}/medium"


def test_stale_backup_requests_are_purged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.backups import service

    monkeypatch.setattr(get_settings(), "backups_dir", str(tmp_path))
    req = tmp_path / ".requests"
    req.mkdir()
    stale = req / "old.req"
    stale.touch()
    import os

    old = datetime.now(UTC).timestamp() - service.STALE_REQUEST_TTL.total_seconds() - 10
    os.utime(stale, (old, old))
    assert service.pending_requests() == 0
    assert not stale.exists()


async def test_delete_hides_backup_and_asks_the_backup_service(
    client: AsyncClient, admin_headers: dict[str, str], backups_dir: Path
) -> None:
    monthly = backups_dir / "monthly" / "20261201T023000Z"
    monthly.mkdir(parents=True)
    for f in ("db.dump", "review-images.tgz", "SHA256SUMS"):
        (monthly / f).write_bytes(b"x")
    listed = (await client.get(f"{API}/admin/backups", headers=admin_headers)).json()["backups"]
    assert {b["kind"] for b in listed} == {"daily", "monthly"}

    gone = await client.delete(f"{API}/admin/backups/daily/20261203T023000Z", headers=admin_headers)
    assert gone.status_code == 202
    assert (backups_dir / ".deletes" / "daily__20261203T023000Z.del").is_file()
    listed = (await client.get(f"{API}/admin/backups", headers=admin_headers)).json()["backups"]
    assert [b["name"] for b in listed] == ["monthly/20261201T023000Z"]  # hidden until the service removes it

    for bad in ("../x", "daily/../../x", "yearly/20261203T023000Z", "daily/20250101T000000Z"):
        r = await client.delete(f"{API}/admin/backups/{bad}", headers=admin_headers)
        assert r.status_code == 404, bad


async def test_schedule_settings_default_save_and_validate(
    client: AsyncClient, admin_headers: dict[str, str]
) -> None:
    url = f"{API}/admin/backups/settings"
    first = (await client.get(url, headers=admin_headers)).json()
    assert first["daily_time"] == "02:30" and first["keep_daily"] == 7 and first["keep_monthly"] == 6
    changed = {**first, "daily_time": "21:15", "keep_daily": 14, "weekly_day": 5}
    changed |= {"keep_weekly": 0, "monthly_day": 15}
    assert (await client.put(url, headers=admin_headers, json=changed)).status_code == 200
    assert (await client.get(url, headers=admin_headers)).json() == changed
    for bad in ({"daily_time": "25:00"}, {"keep_daily": 0}, {"monthly_day": 31}, {"weekly_day": 8}):
        assert (await client.put(url, headers=admin_headers, json={**changed, **bad})).status_code == 422, bad
    await client.put(url, headers=admin_headers, json=first)  # leave the shared test database as found
