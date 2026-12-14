import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import case, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.providers.models import (
    Provider,
    ProviderApiConfig,
    ProviderRawProduct,
    ProviderSyncJob,
    ProviderSyncLog,
    SyncStatus,
)


class ProviderRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # Providers -----------------------------------------------------------
    async def get(self, provider_id: uuid.UUID) -> Provider | None:
        return await self.session.get(Provider, provider_id)

    async def get_by_code(self, code: str) -> Provider | None:
        return await self.session.scalar(select(Provider).where(Provider.code == code))

    async def next_code(self) -> str:
        """Allocate the next Bazarify provider code (BZ-V-0001…). Uses a DB sequence."""
        n = await self.session.scalar(text("SELECT nextval('provider_code_seq')"))
        assert n is not None
        return f"BZ-V-{int(n):04d}"

    async def list_all(self) -> Sequence[Provider]:
        return (await self.session.scalars(select(Provider).order_by(Provider.name))).all()

    async def list_active(self) -> Sequence[Provider]:
        return (await self.session.scalars(select(Provider).where(Provider.is_active.is_(True)))).all()

    async def add(self, provider: Provider) -> Provider:
        self.session.add(provider)
        await self.session.flush()
        await self.session.refresh(provider)
        return provider

    # Credentials ---------------------------------------------------------
    async def get_config(self, provider_id: uuid.UUID) -> ProviderApiConfig | None:
        return await self.session.get(ProviderApiConfig, provider_id)

    async def provider_ids_with_config(self, ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        rows = await self.session.scalars(
            select(ProviderApiConfig.provider_id).where(ProviderApiConfig.provider_id.in_(ids))
        )
        return set(rows)

    async def save_config(self, provider_id: uuid.UUID, encrypted: bytes) -> None:
        stmt = insert(ProviderApiConfig).values(provider_id=provider_id, encrypted_config=encrypted)
        stmt = stmt.on_conflict_do_update(
            index_elements=[ProviderApiConfig.provider_id],
            set_={"encrypted_config": encrypted, "updated_at": func.now()},
        )
        await self.session.execute(stmt)

    # Jobs ----------------------------------------------------------------
    async def get_job(self, job_id: uuid.UUID) -> ProviderSyncJob | None:
        return await self.session.get(ProviderSyncJob, job_id)

    async def add_job(self, job: ProviderSyncJob) -> ProviderSyncJob:
        self.session.add(job)
        await self.session.flush()
        await self.session.refresh(job)
        return job

    async def list_jobs(
        self, *, provider_id: uuid.UUID | None, status: SyncStatus | None, limit: int, offset: int
    ) -> tuple[Sequence[ProviderSyncJob], int]:
        q = select(ProviderSyncJob)
        if provider_id:
            q = q.where(ProviderSyncJob.provider_id == provider_id)
        if status:
            q = q.where(ProviderSyncJob.status == status)
        total = await self.session.scalar(select(func.count()).select_from(q.subquery())) or 0
        rows = await self.session.scalars(
            q.order_by(ProviderSyncJob.created_at.desc()).limit(limit).offset(offset)
        )
        return rows.all(), total

    async def fail_stale_jobs(self, *, running_before: datetime, pending_before: datetime) -> int:
        stmt = (
            update(ProviderSyncJob)
            .where(
                (
                    (ProviderSyncJob.status == SyncStatus.RUNNING)
                    & (ProviderSyncJob.started_at < running_before)
                )
                | (
                    (ProviderSyncJob.status == SyncStatus.PENDING)
                    & (ProviderSyncJob.created_at < pending_before)
                )
            )
            .values(status=SyncStatus.FAILED, finished_at=func.now(), error_message="Marked stale (timeout)")
        )
        result = await self.session.execute(stmt)
        return result.rowcount  # type: ignore[attr-defined,no-any-return]

    # Logs ----------------------------------------------------------------
    async def add_log(self, job_id: uuid.UUID, level: str, message: str, **context: Any) -> None:
        self.session.add(ProviderSyncLog(job_id=job_id, level=level, message=message, context=context))

    async def list_logs(
        self, *, job_id: uuid.UUID | None, level: str | None, limit: int, offset: int
    ) -> tuple[Sequence[ProviderSyncLog], int]:
        q = select(ProviderSyncLog)
        if job_id:
            q = q.where(ProviderSyncLog.job_id == job_id)
        if level:
            q = q.where(ProviderSyncLog.level == level)
        total = await self.session.scalar(select(func.count()).select_from(q.subquery())) or 0
        rows = await self.session.scalars(q.order_by(ProviderSyncLog.id.desc()).limit(limit).offset(offset))
        return rows.all(), total

    # Raw products --------------------------------------------------------
    async def existing_hashes(self, provider_id: uuid.UUID, external_ids: Sequence[str]) -> dict[str, str]:
        rows = await self.session.execute(
            select(ProviderRawProduct.external_id, ProviderRawProduct.payload_hash).where(
                ProviderRawProduct.provider_id == provider_id,
                ProviderRawProduct.external_id.in_(external_ids),
            )
        )
        return {r.external_id: r.payload_hash for r in rows}

    async def upsert_raw(self, rows: list[dict[str, Any]]) -> None:
        """Insert new rows; on conflict refresh `last_seen_at` and bump `last_changed_at` only if the
        payload hash changed (or the product reappeared)."""
        if not rows:
            return
        stmt = insert(ProviderRawProduct).values(rows)
        ex = stmt.excluded
        changed = (ProviderRawProduct.payload_hash != ex.payload_hash) | ProviderRawProduct.is_present.is_(
            False
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[ProviderRawProduct.provider_id, ProviderRawProduct.external_id],
            set_={
                "payload": ex.payload,
                "payload_hash": ex.payload_hash,
                "source_updated_at": ex.source_updated_at,
                "is_present": True,
                "last_seen_at": func.now(),
                "last_changed_at": case((changed, func.now()), else_=ProviderRawProduct.last_changed_at),
            },
        )
        await self.session.execute(stmt)

    async def mark_absent(self, provider_id: uuid.UUID, seen_before: datetime) -> int:
        stmt = (
            update(ProviderRawProduct)
            .where(
                ProviderRawProduct.provider_id == provider_id,
                ProviderRawProduct.is_present.is_(True),
                ProviderRawProduct.last_seen_at < seen_before,
            )
            .values(is_present=False, last_changed_at=func.now())
        )
        result = await self.session.execute(stmt)
        return result.rowcount  # type: ignore[attr-defined,no-any-return]
