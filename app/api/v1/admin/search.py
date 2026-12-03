from typing import Annotated, Any

from fastapi import APIRouter, Depends, status

from app.core.deps import SessionDep, require_permission
from app.modules.search.client import get_client
from app.modules.search.indexer import index_status
from app.modules.users.models import User
from app.workers.celery_app import celery_app

router = APIRouter(prefix="/admin/search", tags=["admin: search"])

CanRead = Annotated[User, Depends(require_permission("catalog:read"))]
CanManage = Annotated[User, Depends(require_permission("catalog:manage"))]


@router.get("/status")
async def search_status(_: CanRead, session: SessionDep) -> dict[str, Any]:
    return await index_status(session, get_client())


@router.post("/reindex", status_code=status.HTTP_202_ACCEPTED)
async def reindex(_: CanManage) -> dict[str, str]:
    """Full rebuild into a new index with an atomic alias swap (no search downtime)."""
    task = celery_app.send_task("app.modules.search.tasks.reindex_all")
    return {"task_id": task.id}
