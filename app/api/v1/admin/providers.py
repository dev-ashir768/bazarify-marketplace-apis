import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status

from app.core.deps import SessionDep, require_permission
from app.core.exceptions import NotFoundError
from app.core.website_cache import CATALOG, CATEGORIES, PRODUCT, STORES, notify_website_revalidate
from app.modules.providers import tasks
from app.modules.providers.adapters.registry import registered_adapters
from app.modules.providers.models import SyncStatus, SyncTrigger
from app.modules.providers.repository import ProviderRepository
from app.modules.providers.schemas import (
    CredentialsIn,
    Page,
    ProviderCreate,
    ProviderOut,
    ProviderUpdate,
    SyncJobOut,
    SyncLogOut,
    SyncRequest,
)
from app.modules.providers.service import ProviderService
from app.modules.stores.service import apply_visibility
from app.modules.users.models import User
from app.workers.dispatch import enqueue_search_index

router = APIRouter(prefix="/admin", tags=["admin: providers"])

CanRead = Annotated[User, Depends(require_permission("providers:read"))]
CanManage = Annotated[User, Depends(require_permission("providers:manage"))]
CanSync = Annotated[User, Depends(require_permission("providers:sync"))]
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]


def _svc(session: SessionDep) -> ProviderService:
    return ProviderService(ProviderRepository(session))


@router.get("/adapters", response_model=list[str])
async def list_adapters(_: CanRead) -> list[str]:
    return registered_adapters()


@router.get("/providers", response_model=list[ProviderOut])
async def list_providers(_: CanRead, session: SessionDep) -> list[ProviderOut]:
    return await _svc(session).list_all()


@router.post("/providers", response_model=ProviderOut, status_code=status.HTTP_201_CREATED)
async def create_provider(data: ProviderCreate, _: CanManage, session: SessionDep) -> ProviderOut:
    return await _svc(session).create(data)


@router.get("/providers/{provider_id}", response_model=ProviderOut)
async def get_provider(provider_id: uuid.UUID, _: CanRead, session: SessionDep) -> ProviderOut:
    return await _svc(session).get(provider_id)


@router.patch("/providers/{provider_id}", response_model=ProviderOut)
async def update_provider(
    provider_id: uuid.UUID, data: ProviderUpdate, _: CanManage, session: SessionDep
) -> ProviderOut:
    out = await _svc(session).update(provider_id, data)
    if data.is_active is None:
        return out
    # An inactive vendor's products leave the storefront; re-activating brings them back.
    touched = await apply_visibility(session, provider_ids=[provider_id])
    await session.commit()
    enqueue_search_index(touched)
    notify_website_revalidate([STORES, CATALOG, PRODUCT, CATEGORIES])
    return out


@router.put("/providers/{provider_id}/credentials", status_code=status.HTTP_204_NO_CONTENT)
async def set_credentials(
    provider_id: uuid.UUID, data: CredentialsIn, _: CanManage, session: SessionDep
) -> Response:
    await _svc(session).set_credentials(provider_id, data.config)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/providers/{provider_id}/sync", response_model=SyncJobOut, status_code=status.HTTP_202_ACCEPTED)
async def trigger_sync(
    provider_id: uuid.UUID, data: SyncRequest, user: CanSync, session: SessionDep
) -> SyncJobOut:
    job = await _svc(session).start_job(provider_id, data.sync_type, SyncTrigger.MANUAL, user.id)
    out = SyncJobOut.model_validate(job)
    await session.commit()  # worker must see the job row
    tasks.dispatch_sync_job(job.id)
    return out


@router.get("/sync-jobs", response_model=Page[SyncJobOut])
async def list_sync_jobs(
    _: CanRead,
    session: SessionDep,
    provider_id: uuid.UUID | None = None,
    status_: Annotated[SyncStatus | None, Query(alias="status")] = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[SyncJobOut]:
    rows, total = await ProviderRepository(session).list_jobs(
        provider_id=provider_id, status=status_, limit=limit, offset=offset
    )
    return Page(items=[SyncJobOut.model_validate(r) for r in rows], total=total, limit=limit, offset=offset)


@router.get("/sync-jobs/{job_id}", response_model=SyncJobOut)
async def get_sync_job(job_id: uuid.UUID, _: CanRead, session: SessionDep) -> SyncJobOut:
    job = await ProviderRepository(session).get_job(job_id)
    if not job:
        raise NotFoundError("Sync job not found")
    return SyncJobOut.model_validate(job)


@router.get("/sync-logs", response_model=Page[SyncLogOut])
async def list_sync_logs(
    _: CanRead,
    session: SessionDep,
    job_id: uuid.UUID | None = None,
    level: str | None = None,
    limit: Limit = 100,
    offset: Offset = 0,
) -> Page[SyncLogOut]:
    rows, total = await ProviderRepository(session).list_logs(
        job_id=job_id, level=level, limit=limit, offset=offset
    )
    return Page(items=[SyncLogOut.model_validate(r) for r in rows], total=total, limit=limit, offset=offset)
