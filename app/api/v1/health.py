from fastapi import APIRouter, Response, status
from sqlalchemy import text

from app.core.db import engine
from app.core.redis import get_redis
from app.modules.search.client import get_client

router = APIRouter(tags=["health"])


@router.get("/health")
async def health() -> dict[str, str]:
    """Liveness: process is up."""
    return {"status": "ok"}


@router.get("/ready")
async def ready(response: Response) -> dict[str, str]:
    """Readiness. Database and Redis are required (503 if down). OpenSearch is reported but not
    required: search falls back to the database."""
    checks: dict[str, str] = {}
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        checks["database"] = "up"
    except Exception:
        checks["database"] = "down"
    try:
        await get_redis().ping()
        checks["redis"] = "up"
    except Exception:
        checks["redis"] = "down"
    try:
        checks["search"] = "up" if await get_client().ping() else "degraded"
    except Exception:
        checks["search"] = "degraded"
    healthy = checks["database"] == "up" and checks["redis"] == "up"
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": "ok" if healthy else "unavailable", **checks}
