import re
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.modules.providers.adapters.registry import registered_adapters
from app.modules.providers.models import SyncStatus, SyncTrigger, SyncType

# Auto-assigned Bazarify codes, or a legacy/manual slug (tests + rare admin creates).
_PROVIDER_CODE = re.compile(r"^(BZ-V-\d{4,6}|[a-z0-9_]{2,50})$")


class ProviderCreate(BaseModel):
    """`code` is optional: omit it and the API allocates the next `BZ-V-0001` style id."""

    code: str | None = Field(default=None, max_length=50)
    name: str = Field(min_length=1, max_length=200)
    adapter_key: str
    base_url: str | None = Field(default=None, max_length=500)
    is_active: bool = True
    sync_interval_minutes: int = Field(default=60, ge=5)
    full_sync_interval_hours: int = Field(default=24, ge=1)
    allowed_image_domains: list[str] = Field(default_factory=list)
    delivery_fee: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=2)

    @field_validator("code")
    @classmethod
    def _code_shape(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        if not _PROVIDER_CODE.match(v):
            raise ValueError("code must be BZ-V-0001 or a lowercase slug (a-z0-9_)")
        return v

    @field_validator("adapter_key")
    @classmethod
    def _known_adapter(cls, v: str) -> str:
        if v not in registered_adapters():
            raise ValueError(f"Unknown adapter. Available: {registered_adapters()}")
        return v


class ProviderUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    base_url: str | None = Field(default=None, max_length=500)
    is_active: bool | None = None
    sync_interval_minutes: int | None = Field(default=None, ge=5)
    full_sync_interval_hours: int | None = Field(default=None, ge=1)
    allowed_image_domains: list[str] | None = None
    delivery_fee: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)


class ProviderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    adapter_key: str
    base_url: str | None
    is_active: bool
    sync_interval_minutes: int
    full_sync_interval_hours: int
    allowed_image_domains: list[str]
    delivery_fee: Decimal
    supports_orders: bool = False
    last_full_sync_at: datetime | None
    last_incremental_sync_at: datetime | None
    has_credentials: bool = False
    created_at: datetime
    updated_at: datetime


class CredentialsIn(BaseModel):
    """Adapter-specific config/credentials. Validated against the adapter's `config_model`.
    Stored encrypted; never returned by any endpoint."""

    config: dict[str, Any]


class SyncRequest(BaseModel):
    sync_type: SyncType = SyncType.INCREMENTAL


class SyncJobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    provider_id: uuid.UUID
    sync_type: SyncType
    trigger: SyncTrigger
    status: SyncStatus
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    items_seen: int
    items_created: int
    items_updated: int
    items_unchanged: int
    items_removed: int
    error_message: str | None


class SyncLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    job_id: uuid.UUID
    level: str
    message: str
    context: dict[str, Any]
    created_at: datetime


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int
