"""Runs one provider sync job end to end.

Flow: mark job running -> build adapter (decrypted creds) -> for each page: diff hashes, upsert raw
products, persist cursor, commit -> (full sync) mark products missing from the provider as absent
-> update provider sync timestamps -> mark job succeeded / failed.

Each page commits on its own, so a crash mid-sync keeps the work already done, and re-running is
safe (upserts are idempotent).
"""

import hashlib
import json
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.crypto import decrypt_json
from app.core.logging import get_logger
from app.modules.providers.adapters.base import AdapterContext, ProviderAdapter, RawProduct
from app.modules.providers.adapters.registry import get_adapter_class
from app.modules.providers.models import Provider, SyncStatus, SyncType
from app.modules.providers.repository import ProviderRepository

log = get_logger(__name__)


def payload_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


async def build_adapter(session: AsyncSession, provider: Provider) -> ProviderAdapter:
    cfg_row = await ProviderRepository(session).get_config(provider.id)
    config = decrypt_json(cfg_row.encrypted_config) if cfg_row else {}
    cls = get_adapter_class(provider.adapter_key)
    return cls(AdapterContext(base_url=provider.base_url, config=config))


class SyncEngine:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self.sessionmaker = sessionmaker

    async def run(self, job_id: uuid.UUID) -> SyncStatus:
        async with self.sessionmaker() as s:
            repo = ProviderRepository(s)
            job = await repo.get_job(job_id)
            if job is None or job.status != SyncStatus.PENDING:
                log.warning("sync_job_skipped", job_id=str(job_id), status=getattr(job, "status", None))
                return job.status if job else SyncStatus.FAILED
            job.status = SyncStatus.RUNNING
            job.started_at = await s.scalar(select(func.now()))  # DB clock, compared with last_seen_at
            await s.commit()
            provider_id, sync_type, started_at = job.provider_id, job.sync_type, job.started_at

        adapter: ProviderAdapter | None = None
        try:
            async with self.sessionmaker() as s:
                provider = await s.get(Provider, provider_id)
                assert provider is not None
                adapter = await build_adapter(s, provider)
                cursor = provider.sync_cursor
                has_full = provider.last_full_sync_at is not None

            if sync_type == SyncType.INCREMENTAL and not (
                adapter.supports_incremental and has_full and cursor
            ):
                await self._log(job_id, "info", "Incremental not possible; running full sync")
                sync_type = SyncType.FULL
            await self._log(job_id, "info", f"{sync_type.value} sync started")

            last_cursor = cursor
            async for page in adapter.iter_products(
                cursor=cursor if sync_type == SyncType.INCREMENTAL else None
            ):
                await self._store_page(job_id, provider_id, page.items)
                if page.next_cursor is not None:
                    last_cursor = page.next_cursor

            async with self.sessionmaker() as s:
                repo = ProviderRepository(s)
                job = await repo.get_job(job_id)
                provider = await s.get(Provider, provider_id)
                assert job is not None and provider is not None
                if sync_type == SyncType.FULL:
                    assert started_at is not None
                    job.items_removed = await repo.mark_absent(provider_id, started_at)
                    provider.last_full_sync_at = started_at
                else:
                    provider.last_incremental_sync_at = started_at
                provider.sync_cursor = last_cursor
                job.sync_type = sync_type
                job.status = SyncStatus.SUCCEEDED
                job.finished_at = func.now()
                await repo.add_log(
                    job_id,
                    "info",
                    "Sync finished",
                    seen=job.items_seen,
                    created=job.items_created,
                    updated=job.items_updated,
                    removed=job.items_removed,
                )
                await s.commit()
            log.info("sync_job_succeeded", job_id=str(job_id))
            return SyncStatus.SUCCEEDED
        except Exception as exc:
            log.exception("sync_job_failed", job_id=str(job_id))
            async with self.sessionmaker() as s:
                repo = ProviderRepository(s)
                job = await repo.get_job(job_id)
                assert job is not None
                job.status = SyncStatus.FAILED
                job.finished_at = func.now()
                job.error_message = f"{type(exc).__name__}: {exc}"[:2000]
                await repo.add_log(job_id, "error", job.error_message)
                await s.commit()
            return SyncStatus.FAILED
        finally:
            if adapter is not None:
                await adapter.aclose()

    async def _store_page(self, job_id: uuid.UUID, provider_id: uuid.UUID, items: list[RawProduct]) -> None:
        if not items:
            return
        unique = {i.external_id: i for i in items}  # last one wins if a page repeats an id
        hashes = {ext_id: payload_hash(i.payload) for ext_id, i in unique.items()}
        rows: list[dict[str, Any]] = [
            {
                "provider_id": provider_id,
                "external_id": ext_id,
                "payload": i.payload,
                "payload_hash": hashes[ext_id],
                "source_updated_at": i.source_updated_at,
            }
            for ext_id, i in unique.items()
        ]
        async with self.sessionmaker() as s:
            repo = ProviderRepository(s)
            existing = await repo.existing_hashes(provider_id, list(unique))
            created = sum(1 for ext_id in hashes if ext_id not in existing)
            updated = sum(1 for ext_id, h in hashes.items() if ext_id in existing and existing[ext_id] != h)
            await repo.upsert_raw(rows)
            job = await repo.get_job(job_id)
            assert job is not None
            job.items_seen += len(rows)
            job.items_created += created
            job.items_updated += updated
            job.items_unchanged += len(rows) - created - updated
            await s.commit()

    async def _log(self, job_id: uuid.UUID, level: str, message: str) -> None:
        async with self.sessionmaker() as s:
            await ProviderRepository(s).add_log(job_id, level, message)
            await s.commit()
