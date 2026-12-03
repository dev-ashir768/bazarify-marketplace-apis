from typing import Annotated, Any

from fastapi import APIRouter, Depends

from app.core.deps import SessionDep, require_permission
from app.modules.system import retention
from app.modules.system.health import snapshot
from app.modules.users.models import User

router = APIRouter(prefix="/admin/system", tags=["admin: system"])

CanRead = Annotated[User, Depends(require_permission("analytics:read"))]


@router.get("/health")
async def system_health(_: CanRead, session: SessionDep) -> dict[str, Any]:
    """Disk per filesystem (warning/critical thresholds), database and table sizes, Redis memory
    and queue backlogs, OpenSearch cluster + disk, last background job runs."""
    return await snapshot(session)


@router.get("/retention")
async def retention_status(_: CanRead, session: SessionDep) -> dict[str, Any]:
    """Per table: configured policy, row count, oldest row. Configure with RETENTION_*_DAYS."""
    return {"policies": await retention.status(session), "problems": retention.validate_settings()}
