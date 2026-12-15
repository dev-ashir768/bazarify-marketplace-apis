from typing import Annotated, Any

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel

from app.core.deps import SessionDep, require_permission
from app.core.exceptions import ConflictError
from app.core.redis import get_redis
from app.modules.search.client import get_client
from app.modules.search.indexer import index_status
from app.modules.search.maintenance import clear_read_only, prune_unused_indices
from app.modules.users.models import User
from app.workers.celery_app import celery_app
from app.workers.dispatch import REINDEX_LOCK_TTL, reindex_lock_key

router = APIRouter(prefix="/admin/search", tags=["admin: search"])

CanRead = Annotated[User, Depends(require_permission("catalog:read"))]
CanManage = Annotated[User, Depends(require_permission("catalog:manage"))]


class SearchStatus(BaseModel):
    available: bool
    error: str | None = None
    cluster_status: str | None = None
    index: str | None = None
    documents: int = 0
    db_searchable_products: int = 0
    in_sync: bool = False
    mapping_version: int | None = None
    index_mapping_version: int | None = None
    outdated: bool = False
    rebuilding: bool = False  # a full rebuild is queued or running
    read_only_blocked: bool = False  # flood-stage / disk write lock
    unused_index_count: int = 0  # product indices not behind the live alias


@router.get("/status", response_model=SearchStatus)
async def search_status(_: CanRead, session: SessionDep) -> SearchStatus:
    data = await index_status(session, get_client())
    rebuilding = bool(await get_redis().exists(reindex_lock_key()))
    return SearchStatus.model_validate({**data, "rebuilding": rebuilding})


@router.post("/reindex", status_code=status.HTTP_202_ACCEPTED)
async def reindex(_: CanManage) -> dict[str, str]:
    """Full rebuild into a new index with an atomic alias swap (no search downtime).
    One at a time: 409 while a rebuild is queued or running."""
    if not await get_redis().set(reindex_lock_key(), "1", nx=True, ex=REINDEX_LOCK_TTL):
        raise ConflictError("The search index is already being rebuilt")
    task = celery_app.send_task("app.modules.search.tasks.reindex_all")
    return {"task_id": task.id}


@router.post("/clear-read-only")
async def clear_search_read_only(_: CanManage) -> dict[str, Any]:
    """Clear OpenSearch flood-stage write locks so indexing can write again."""
    return await clear_read_only(get_client())


@router.post("/prune-indices")
async def prune_search_indices(_: CanManage) -> dict[str, Any]:
    """Delete product indices that are not behind the live alias (frees OpenSearch disk).
    409 while a rebuild is queued or running — rebuild may still need the old index briefly."""
    if await get_redis().exists(reindex_lock_key()):
        raise ConflictError("Cannot prune indices while the search index is being rebuilt")
    return await prune_unused_indices(get_client())
