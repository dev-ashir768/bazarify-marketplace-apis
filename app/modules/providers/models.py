"""Provider integration tables (SRS 5, 17).

- providers               : one row per 3PL provider + sync state
- provider_api_configs    : encrypted credentials/config (never returned by the API)
- provider_sync_jobs      : one row per sync run (full / incremental)
- provider_sync_logs      : log lines for a job
- provider_raw_products   : latest raw payload per external product (input to Phase 3 normalizer)
"""

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin


class SyncType(enum.StrEnum):
    FULL = "full"
    INCREMENTAL = "incremental"


class SyncStatus(enum.StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class SyncTrigger(enum.StrEnum):
    SCHEDULE = "schedule"
    MANUAL = "manual"


def _enum(e: type[enum.Enum], name: str) -> Enum:
    return Enum(e, name=name, values_callable=lambda x: [m.value for m in x])


class Provider(TimestampMixin, Base):
    __tablename__ = "providers"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    code: Mapped[str] = mapped_column(String(50), unique=True)  # stable slug, e.g. "acme_3pl"
    name: Mapped[str] = mapped_column(String(200))
    adapter_key: Mapped[str] = mapped_column(String(50))  # key in the adapter registry
    base_url: Mapped[str | None] = mapped_column(String(500))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # COD delivery fee charged once per order for this vendor's part (each vendor ships separately).
    delivery_fee: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"), server_default="0")

    # Schedule
    sync_interval_minutes: Mapped[int] = mapped_column(Integer, default=60)
    full_sync_interval_hours: Mapped[int] = mapped_column(Integer, default=24)
    # Image downloads are restricted to these hosts (SSRF protection, SRS 8.1 / 20)
    allowed_image_domains: Mapped[list[str]] = mapped_column(JSONB, default=list)

    # Sync state
    last_full_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_incremental_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Adapter-defined cursor for incremental sync (timestamp, token, ...)
    sync_cursor: Mapped[str | None] = mapped_column(String(500))


class ProviderApiConfig(TimestampMixin, Base):
    __tablename__ = "provider_api_configs"

    provider_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("providers.id", ondelete="CASCADE"), primary_key=True
    )
    # Fernet-encrypted JSON: {"api_key": "...", ...}. Shape is defined by each adapter.
    encrypted_config: Mapped[bytes] = mapped_column(LargeBinary)


class ProviderSyncJob(Base):
    __tablename__ = "provider_sync_jobs"
    __table_args__ = (
        # DB-enforced: at most one active job per provider.
        Index(
            "uq_provider_sync_jobs_one_active",
            "provider_id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    provider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("providers.id", ondelete="CASCADE"), index=True)
    sync_type: Mapped[SyncType] = mapped_column(_enum(SyncType, "sync_type"))
    trigger: Mapped[SyncTrigger] = mapped_column(_enum(SyncTrigger, "sync_trigger"))
    status: Mapped[SyncStatus] = mapped_column(_enum(SyncStatus, "sync_status"), default=SyncStatus.PENDING)
    triggered_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    items_seen: Mapped[int] = mapped_column(Integer, default=0)
    items_created: Mapped[int] = mapped_column(Integer, default=0)
    items_updated: Mapped[int] = mapped_column(Integer, default=0)
    items_unchanged: Mapped[int] = mapped_column(Integer, default=0)
    items_removed: Mapped[int] = mapped_column(Integer, default=0)
    error_message: Mapped[str | None] = mapped_column(Text)


class ProviderSyncLog(Base):
    __tablename__ = "provider_sync_logs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("provider_sync_jobs.id", ondelete="CASCADE"), index=True
    )
    level: Mapped[str] = mapped_column(String(10))
    message: Mapped[str] = mapped_column(Text)
    context: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProviderRawProduct(Base):
    __tablename__ = "provider_raw_products"
    __table_args__ = (UniqueConstraint("provider_id", "external_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    provider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("providers.id", ondelete="CASCADE"))
    external_id: Mapped[str] = mapped_column(String(255))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    payload_hash: Mapped[str] = mapped_column(String(64))  # sha256 of canonical JSON -> change detection
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_present: Mapped[bool] = mapped_column(Boolean, default=True)  # False = gone from provider
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # What the catalog normalizer last consumed. A row needs normalizing when these differ
    # from (payload_hash, is_present).
    normalized_hash: Mapped[str | None] = mapped_column(String(64))
    normalized_present: Mapped[bool | None] = mapped_column(Boolean)
    normalize_error: Mapped[str | None] = mapped_column(Text)
