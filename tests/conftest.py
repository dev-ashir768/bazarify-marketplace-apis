"""Test setup: points the app at a separate `<db>_test` database and migrates it.

Requires local infra running (`make infra`). Integration tests are skipped if Postgres is unreachable.
"""

import os
import subprocess
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from dotenv import dotenv_values
from httpx import ASGITransport, AsyncClient

_env = dotenv_values(".env")
_base_url = os.environ.get("DATABASE_URL") or _env.get("DATABASE_URL") or ""
_admin_url, _, _db = _base_url.rpartition("/")
TEST_DATABASE_URL = f"{_admin_url}/{_db}_test"

os.environ["APP_ENV"] = "test"
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production-use-0123456789")
os.environ.setdefault("CREDENTIALS_ENCRYPTION_KEY", "rQ1n0kq3cX5S7m1o3Xb1C2l3a4b5c6d7e8f9g0h1i2k=")
os.environ["OPENSEARCH_INDEX_PREFIX"] = "bazarify_test"  # never touch the dev index
os.environ["RATE_LIMITS_ENABLED"] = "false"  # limits get dedicated tests (test_auth_security.py)


@pytest.fixture(autouse=True)
def sent_tasks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any, Any]]:
    """Tests never enqueue real Celery messages; dispatched tasks are recorded here instead."""
    sent: list[tuple[str, Any, Any]] = []

    def _send_task(name: str, args: Any = None, kwargs: Any = None, **_: Any) -> Any:
        sent.append((name, args, kwargs))
        return type("AsyncResultStub", (), {"id": "test-task"})()

    monkeypatch.setattr("app.workers.celery_app.celery_app.send_task", _send_task)
    return sent


def _prepare_database() -> bool:
    import asyncio

    import asyncpg

    async def _create() -> None:
        dsn = f"{_admin_url}/postgres".replace("postgresql+asyncpg", "postgresql")
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{_db}_test" WITH (FORCE)')
            await conn.execute(f'CREATE DATABASE "{_db}_test"')
        finally:
            await conn.close()

    try:
        asyncio.run(_create())
    except OSError:
        return False
    subprocess.run(["alembic", "upgrade", "head"], check=True, capture_output=True)  # noqa: S607
    return True


DB_AVAILABLE = _prepare_database()


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    if not DB_AVAILABLE:
        pytest.skip("Postgres not reachable; run `make infra`")
    from app.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def sessionmaker() -> AsyncIterator[Any]:
    if not DB_AVAILABLE:
        pytest.skip("Postgres not reachable; run `make infra`")
    from app.core.db import worker_sessionmaker

    sm, engine = worker_sessionmaker()
    yield sm
    await engine.dispose()


@pytest.fixture
async def admin_headers(client: AsyncClient, sessionmaker: Any) -> dict[str, str]:
    """Registers a fresh user, grants the super_admin role, returns auth headers."""
    from app.modules.users.repository import UserRepository

    email = f"admin-{uuid.uuid4().hex[:8]}@example.com"
    creds = {"email": email, "password": "admin-password-123"}
    assert (await client.post("/api/v1/auth/register", json=creds)).status_code == 201
    async with sessionmaker() as s:
        repo = UserRepository(s)
        user = await repo.get_by_email(email)
        role = await repo.get_role("super_admin")
        assert user and role
        user.roles.append(role)
        await s.commit()
    tokens = (await client.post("/api/v1/auth/login", json=creds)).json()
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def pending_index_ids() -> set[str]:
    """Product ids queued for (debounced) search indexing."""
    from app.workers.dispatch import pending_key, sync_redis

    return set(sync_redis().smembers(pending_key()))
