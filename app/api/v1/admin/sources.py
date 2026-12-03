"""Vendor sources (Orio): browse the vendor directory, see a vendor's stores, import it and
choose which stores to sync.

Flow in the portal:
  1. POST /admin/sources (once; token)  ->  POST /admin/sources/{id}/refresh (vendor directory)
  2. GET  /admin/sources/{id}/vendors?has_products=true&q=...     list vendors
  3. GET  /admin/sources/{id}/vendors/{vendor_id}?live=true       its stores (fresh counts)
  4. POST /admin/sources/{id}/vendors/{vendor_id}/import {store_ids}   -> provider + first sync
  5. PUT  /admin/sources/{id}/vendors/{vendor_id}/stores {store_ids}   change stores (+ sync)
     POST /admin/sources/{id}/vendors/{vendor_id}/sync                 sync again now
After import the vendor is a normal provider: scheduled syncs, orders, performance, etc.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.core.deps import SessionDep, require_permission
from app.core.exceptions import AppError
from app.modules.providers import tasks as provider_tasks
from app.modules.providers.adapters.orio.client import DEFAULT_BASE_URL
from app.modules.providers.models import Provider, SyncTrigger, SyncType
from app.modules.providers.repository import ProviderRepository
from app.modules.providers.service import ProviderService
from app.modules.sources.models import SourceVendor, VendorSource
from app.modules.sources.service import SourceService
from app.modules.sources.tasks import refresh_source
from app.modules.users.models import User

router = APIRouter(prefix="/admin/sources", tags=["admin: vendor sources"])

CanRead = Annotated[User, Depends(require_permission("providers:read"))]
CanManage = Annotated[User, Depends(require_permission("providers:manage"))]
CanSync = Annotated[User, Depends(require_permission("providers:sync"))]


class SourceIn(BaseModel):
    code: str = Field(pattern=r"^[a-z][a-z0-9_]{1,29}$")
    name: str = Field(min_length=1, max_length=200)
    adapter_key: str = "orio"
    api_base_url: str = Field(default=DEFAULT_BASE_URL, pattern=r"^https://")
    token: str = Field(min_length=10, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    token: str | None = Field(default=None, min_length=10, max_length=500)  # also updates imported vendors
    is_active: bool | None = None


class SourceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    adapter_key: str
    api_base_url: str
    is_active: bool
    vendor_count: int
    last_refreshed_at: datetime | None
    last_refresh_error: str | None


class StoreOut(BaseModel):
    id: int
    name: str
    domain: str | None
    product_count: int
    shipment_count: int
    enabled: bool = False  # synced into our catalog


class VendorListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    external_id: str
    name: str
    business_name: str | None
    store_count: int
    product_count: int
    shipment_count: int
    provider_id: uuid.UUID | None
    refreshed_at: datetime | None


class VendorDetail(VendorListItem):
    stores: list[StoreOut]
    provider: dict[str, Any] | None = None


class VendorPage(BaseModel):
    items: list[VendorListItem]
    total: int
    limit: int
    offset: int


class ImportIn(BaseModel):
    store_ids: list[int] = Field(default_factory=list)  # Orio customer_platform_id
    name: str | None = Field(default=None, max_length=200)  # default: vendor/store name
    delivery_fee: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=2)


class StoresIn(BaseModel):
    store_ids: list[int]


class JobRef(BaseModel):
    provider_id: uuid.UUID
    job_id: uuid.UUID | None


async def _detail(svc: SourceService, v: SourceVendor) -> VendorDetail:
    enabled = set(await svc.enabled_store_ids(v.provider_id))
    provider_info = None
    if v.provider_id:
        p = await svc.s.get(Provider, v.provider_id)
        if p:
            provider_info = {
                "id": p.id,
                "code": p.code,
                "name": p.name,
                "is_active": p.is_active,
                "delivery_fee": str(p.delivery_fee),
                "last_full_sync_at": p.last_full_sync_at,
            }
    return VendorDetail(
        **VendorListItem.model_validate(v).model_dump(),
        stores=[StoreOut(**s, enabled=s["id"] in enabled) for s in v.stores],
        provider=provider_info,
    )


@router.post("", response_model=SourceOut, status_code=status.HTTP_201_CREATED)
async def create_source(data: SourceIn, _: CanManage, session: SessionDep) -> SourceOut:
    source = await SourceService(session).create(
        data.code, data.name, data.adapter_key, data.api_base_url, data.token
    )
    return SourceOut.model_validate(source)


@router.get("", response_model=list[SourceOut])
async def list_sources(_: CanRead, session: SessionDep) -> list[SourceOut]:
    return [
        SourceOut.model_validate(s)
        for s in await session.scalars(select(VendorSource).order_by(VendorSource.name))
    ]


@router.patch("/{source_id}", response_model=SourceOut)
async def update_source(
    source_id: uuid.UUID, data: SourceUpdate, _: CanManage, session: SessionDep
) -> SourceOut:
    svc = SourceService(session)
    source = await svc.get(source_id)
    if data.name is not None:
        source.name = data.name
    if data.is_active is not None:
        source.is_active = data.is_active
    if data.token:
        await svc.set_token(source, data.token)
    await session.flush()
    return SourceOut.model_validate(source)


@router.post("/{source_id}/refresh", status_code=status.HTTP_202_ACCEPTED)
async def refresh(source_id: uuid.UUID, _: CanSync, session: SessionDep) -> dict[str, str]:
    """Reload the vendor directory in the background (~1 min). Watch `last_refreshed_at`."""
    await SourceService(session).get(source_id)
    return {"task_id": refresh_source.delay(str(source_id)).id}


@router.get("/{source_id}/vendors", response_model=VendorPage)
async def list_vendors(
    source_id: uuid.UUID,
    _: CanRead,
    session: SessionDep,
    q: Annotated[str | None, Query(description="vendor name, id (OR-...), store name or domain")] = None,
    has_products: bool | None = None,
    imported: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> VendorPage:
    svc = SourceService(session)
    rows, total = await svc.list_vendors(
        await svc.get(source_id),
        q=q,
        has_products=has_products,
        imported=imported,
        limit=limit,
        offset=offset,
    )
    return VendorPage(
        items=[VendorListItem.model_validate(v) for v in rows], total=total, limit=limit, offset=offset
    )


@router.get("/{source_id}/vendors/{vendor_id}", response_model=VendorDetail)
async def get_vendor(
    source_id: uuid.UUID, vendor_id: uuid.UUID, _: CanRead, session: SessionDep, live: bool = False
) -> VendorDetail:
    """`live=true` reloads this vendor's stores from the platform first."""
    svc = SourceService(session)
    return await _detail(svc, await svc.vendor(await svc.get(source_id), vendor_id, live=live))


@router.post(
    "/{source_id}/vendors/{vendor_id}/import", response_model=JobRef, status_code=status.HTTP_201_CREATED
)
async def import_vendor(
    source_id: uuid.UUID, vendor_id: uuid.UUID, data: ImportIn, user: CanManage, session: SessionDep
) -> JobRef:
    """Create the provider for this vendor and sync the chosen stores' products."""
    svc = SourceService(session)
    provider, job = await svc.import_vendor(
        await svc.get(source_id),
        vendor_id,
        data.store_ids,
        name=data.name,
        delivery_fee=data.delivery_fee,
        user_id=user.id,
    )
    out = JobRef(provider_id=provider.id, job_id=job.id if job else None)
    await session.commit()
    if job:
        provider_tasks.dispatch_sync_job(job.id)
    return out


@router.put("/{source_id}/vendors/{vendor_id}/stores", response_model=JobRef)
async def set_stores(
    source_id: uuid.UUID, vendor_id: uuid.UUID, data: StoresIn, user: CanManage, session: SessionDep
) -> JobRef:
    """Sync exactly these stores. Products of stores taken out are removed by the sync started here."""
    svc = SourceService(session)
    v, job = await svc.set_stores(await svc.get(source_id), vendor_id, data.store_ids, user.id)
    assert v.provider_id is not None
    out = JobRef(provider_id=v.provider_id, job_id=job.id if job else None)
    await session.commit()
    if job:
        provider_tasks.dispatch_sync_job(job.id)
    return out


@router.post(
    "/{source_id}/vendors/{vendor_id}/sync", response_model=JobRef, status_code=status.HTTP_202_ACCEPTED
)
async def sync_vendor(
    source_id: uuid.UUID, vendor_id: uuid.UUID, user: CanSync, session: SessionDep
) -> JobRef:
    svc = SourceService(session)
    v = await svc.vendor(await svc.get(source_id), vendor_id)
    if v.provider_id is None:
        raise AppError("Import the vendor first")
    job = await ProviderService(ProviderRepository(session)).start_job(
        v.provider_id, SyncType.FULL, SyncTrigger.MANUAL, user.id
    )
    out = JobRef(provider_id=v.provider_id, job_id=job.id)
    await session.commit()
    provider_tasks.dispatch_sync_job(job.id)
    return out
