"""Backups for admins: list, back up now, delete, and a one-time download link (zip)."""

import asyncio
from dataclasses import asdict
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, status
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.deps import SessionDep, require_permission
from app.modules.audit.models import AuditLog
from app.modules.backups import service
from app.modules.backups.settings import BackupSettings, load_backup_settings, save_backup_settings
from app.modules.users.models import User

admin_router = APIRouter(prefix="/admin/backups", tags=["admin: backups"])
public_router = APIRouter(tags=["backups"])

CanManage = Annotated[User, Depends(require_permission("backups:manage"))]


class BackupOut(BaseModel):
    name: str
    kind: str
    created_at: datetime
    size_bytes: int


class BackupListOut(BaseModel):
    backups: list[BackupOut]
    pending_requests: int


class DownloadLinkIn(BaseModel):
    name: str  # e.g. "daily/20261203T023000Z"


class DownloadLinkOut(BaseModel):
    url: str
    expires_at: datetime


@admin_router.get("", response_model=BackupListOut)
async def list_backups(_: CanManage) -> BackupListOut:
    items = await asyncio.to_thread(service.list_backups)
    return BackupListOut(
        backups=[BackupOut(**asdict(b)) for b in items],
        pending_requests=service.pending_requests(),
    )


@admin_router.get("/settings", response_model=BackupSettings)
async def get_backup_settings(_: CanManage, session: SessionDep) -> BackupSettings:
    return await load_backup_settings(session)


@admin_router.put("/settings", response_model=BackupSettings)
async def put_backup_settings(data: BackupSettings, _: CanManage, session: SessionDep) -> BackupSettings:
    """Schedule + how many to keep. The backup service reads it within ~30 seconds."""
    return await save_backup_settings(session, data)


@admin_router.post("", status_code=status.HTTP_202_ACCEPTED)
async def backup_now(_: CanManage) -> dict[str, int | str]:
    """The backup service picks this up within ~30 seconds; refresh the list to see it."""
    pending = await asyncio.to_thread(service.request_backup)
    return {"status": "requested", "pending_requests": pending}


@admin_router.delete("/{kind}/{stamp}", status_code=status.HTTP_202_ACCEPTED)
async def delete_backup(kind: str, stamp: str, _: CanManage) -> dict[str, str]:
    """Removes one backup. The backup service deletes the files within ~30 seconds; the backup
    disappears from the list straight away. (Audited like every other change.)"""
    await asyncio.to_thread(service.request_delete, f"{kind}/{stamp}")
    return {"status": "requested"}


@admin_router.post("/download-link", response_model=DownloadLinkOut)
async def create_download_link(data: DownloadLinkIn, user: CanManage) -> DownloadLinkOut:
    """One-time link, valid 10 minutes. Opening it in a browser downloads the zip."""
    token, expires = service.make_download_token(data.name, user.id)
    s = get_settings()
    return DownloadLinkOut(
        url=s.api_url(f"{s.api_v1_prefix}/backups/download?token={token}"), expires_at=expires
    )


@public_router.get("/backups/download", response_class=FileResponse)
async def download_backup(token: str) -> FileResponse:
    """No Authorization header (so a plain browser click works): the signed one-time token is the
    credential. Every download is audited."""
    name, user_id = await service.consume_download_token(token)
    path = await asyncio.to_thread(service.build_zip, name)
    async with SessionLocal() as s:
        actor = await s.get(User, user_id)
        s.add(
            AuditLog(
                actor_id=actor.id if actor else None,
                actor_email=actor.email if actor else None,
                action="DOWNLOAD /backups/{name}",
                resource_type="backups",
                resource_id=name[-16:],
                status_code=200,
                changes={"backup": name, "bytes": path.stat().st_size},
            )
        )
        await s.commit()
    return FileResponse(path, media_type="application/zip", filename=path.name)
