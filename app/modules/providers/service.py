"""Admin-facing provider operations: CRUD, credentials, starting sync jobs, scheduling."""

import enum
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import SecretBytes, SecretStr, ValidationError
from sqlalchemy.exc import IntegrityError

from app.core.crypto import encrypt_json
from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.modules.providers.adapters.registry import get_adapter_class
from app.modules.providers.models import Provider, ProviderSyncJob, SyncTrigger, SyncType
from app.modules.providers.repository import ProviderRepository
from app.modules.providers.schemas import ProviderCreate, ProviderOut, ProviderUpdate

STALE_RUNNING_AFTER = timedelta(hours=6)
STALE_PENDING_AFTER = timedelta(hours=1)


class ProviderService:
    def __init__(self, repo: ProviderRepository) -> None:
        self.repo = repo

    async def _get(self, provider_id: uuid.UUID) -> Provider:
        provider = await self.repo.get(provider_id)
        if not provider:
            raise NotFoundError("Provider not found")
        return provider

    async def _out(self, providers: Sequence[Provider]) -> list[ProviderOut]:
        with_cfg = await self.repo.provider_ids_with_config([p.id for p in providers])
        return [
            ProviderOut.model_validate(p).model_copy(
                update={
                    "has_credentials": p.id in with_cfg,
                    "supports_orders": get_adapter_class(p.adapter_key).can_order(),
                }
            )
            for p in providers
        ]

    async def list_all(self) -> list[ProviderOut]:
        return await self._out(await self.repo.list_all())

    async def get(self, provider_id: uuid.UUID) -> ProviderOut:
        return (await self._out([await self._get(provider_id)]))[0]

    async def create(self, data: ProviderCreate) -> ProviderOut:
        payload = data.model_dump()
        code = payload.get("code") or await self.repo.next_code()
        if await self.repo.get_by_code(code):
            raise ConflictError("Provider code already exists")
        payload["code"] = code
        provider = await self.repo.add(Provider(**payload))
        return (await self._out([provider]))[0]

    async def update(self, provider_id: uuid.UUID, data: ProviderUpdate) -> ProviderOut:
        provider = await self._get(provider_id)
        for key, value in data.model_dump(exclude_unset=True).items():
            setattr(provider, key, value)
        await self.repo.session.flush()
        await self.repo.session.refresh(provider)
        return (await self._out([provider]))[0]

    async def set_credentials(self, provider_id: uuid.UUID, config: dict[str, object]) -> None:
        provider = await self._get(provider_id)
        model = get_adapter_class(provider.adapter_key).config_model
        try:
            validated = model.model_validate(config)
        except ValidationError as exc:
            # Report field names only, never values (they may be secrets).
            fields = sorted({".".join(map(str, e["loc"])) for e in exc.errors()})
            raise AppError(f"Invalid config for adapter '{provider.adapter_key}': {fields}") from None
        await self.repo.save_config(provider.id, encrypt_json(_plain(validated.model_dump())))

    async def start_job(
        self,
        provider_id: uuid.UUID,
        sync_type: SyncType,
        trigger: SyncTrigger,
        triggered_by: uuid.UUID | None = None,
    ) -> ProviderSyncJob:
        provider = await self._get(provider_id)
        if not provider.is_active:
            raise AppError("Provider is inactive")
        try:
            async with self.repo.session.begin_nested():
                return await self.repo.add_job(
                    ProviderSyncJob(
                        provider_id=provider.id,
                        sync_type=sync_type,
                        trigger=trigger,
                        triggered_by=triggered_by,
                    )
                )
        except IntegrityError:
            raise ConflictError("A sync is already pending or running for this provider") from None

    async def due_jobs(self, now: datetime | None = None) -> list[ProviderSyncJob]:
        """Create jobs for providers whose schedule is due. Also expires stuck jobs."""
        now = now or datetime.now(UTC)
        await self.repo.fail_stale_jobs(
            running_before=now - STALE_RUNNING_AFTER, pending_before=now - STALE_PENDING_AFTER
        )
        jobs: list[ProviderSyncJob] = []
        for p in await self.repo.list_active():
            sync_type = _due_sync_type(p, now)
            if sync_type is None:
                continue
            try:
                jobs.append(await self.start_job(p.id, sync_type, SyncTrigger.SCHEDULE))
            except ConflictError:
                continue
        return jobs


def _plain(value: Any) -> Any:
    """JSON-safe dump that keeps secret values (model_dump(mode="json") would mask SecretStr as
    '**********' and the real token would be lost). The result is encrypted before storage."""
    if isinstance(value, SecretStr | SecretBytes):
        secret = value.get_secret_value()
        return secret.decode() if isinstance(secret, bytes) else secret
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, enum.Enum):
        return value.value
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return str(value)


def _due_sync_type(p: Provider, now: datetime) -> SyncType | None:
    if p.last_full_sync_at is None or now - p.last_full_sync_at >= timedelta(
        hours=p.full_sync_interval_hours
    ):
        return SyncType.FULL
    last_any = max(filter(None, [p.last_full_sync_at, p.last_incremental_sync_at]))
    if now - last_any >= timedelta(minutes=p.sync_interval_minutes):
        return SyncType.INCREMENTAL
    return None
