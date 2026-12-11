import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Text, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.crypto import decrypt_json, encrypt_json
from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.core.logging import get_logger
from app.modules.providers.adapters.orio.client import OrioClient, OrioError
from app.modules.providers.models import Provider, ProviderSyncJob, SyncTrigger, SyncType
from app.modules.providers.repository import ProviderRepository
from app.modules.providers.schemas import ProviderCreate
from app.modules.providers.service import ProviderService
from app.modules.sources.models import SourceVendor, VendorSource

log = get_logger(__name__)
SUPPORTED = {"orio"}
IMAGE_DOMAINS = {"orio": ["oms.getorio.com"]}


def orio_token() -> str:
    """The Orio API token, from ORIO_API_TOKEN in the API's .env."""
    token = get_settings().orio_api_token
    if token is None or not token.get_secret_value().strip():
        raise AppError("ORIO_API_TOKEN is not set in the API's .env")
    return token.get_secret_value().strip()


def _client(source: VendorSource) -> OrioClient:
    return OrioClient(orio_token(), source.api_base_url)


def _store(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["customer_platform_id"]),
        "domain": row.get("store") or None,
        "name": (row.get("website_name") or row.get("store") or str(row["customer_platform_id"])).strip()[
            :200
        ],
        "product_count": int(row.get("product_count") or 0),
        "shipment_count": int(row.get("shipment_count") or 0),
    }


def _display_name(business_name: str | None, stores: list[dict[str, Any]], acno: str) -> str:
    if business_name and business_name.strip():
        return business_name.strip()[:200]
    named = sorted(stores, key=lambda s: -s["product_count"])
    return (named[0]["name"] if named else acno)[:200]


class SourceService:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, source_id: uuid.UUID) -> VendorSource:
        source = await self.s.get(VendorSource, source_id)
        if source is None:
            raise NotFoundError("Source not found")
        return source

    async def create(self, code: str, name: str, adapter_key: str, api_base_url: str) -> VendorSource:
        if adapter_key not in SUPPORTED:
            raise AppError(f"Unsupported source adapter; available: {sorted(SUPPORTED)}")
        if await self.s.scalar(select(VendorSource.id).where(VendorSource.code == code)):
            raise ConflictError("A source with this code already exists")
        source = VendorSource(
            code=code,
            name=name,
            adapter_key=adapter_key,
            api_base_url=api_base_url,
            encrypted_token=encrypt_json({}),  # legacy column: the token now lives in .env
        )
        self.s.add(source)
        await self.s.flush()
        return source

    async def ensure_orio(self) -> VendorSource | None:
        """Create the Orio source when ORIO_API_TOKEN is set and it doesn't exist yet.
        Returns the new source (caller should refresh its directory), else None."""
        settings = get_settings()
        if settings.orio_api_token is None or not settings.orio_api_token.get_secret_value().strip():
            return None
        if await self.s.scalar(select(VendorSource.id).where(VendorSource.adapter_key == "orio")):
            return None
        return await self.create("orio", "Orio", "orio", settings.orio_api_base_url)

    # --- Directory -----------------------------------------------------------------------------
    async def refresh(self, source: VendorSource) -> dict[str, int]:
        """Pull the whole vendor list + every vendor's stores from the platform."""
        client = _client(source)
        try:
            brands = await client.brands()
            details = await client.brand_details([str(b["acno"]) for b in brands if b.get("acno")])
        except OrioError as exc:
            source.last_refresh_error = str(exc)[:1000]
            await self.s.flush()
            raise AppError(f"Refresh failed: {exc}") from exc
        finally:
            await client.aclose()

        stores: dict[str, list[dict[str, Any]]] = {}
        for row in details:
            if row.get("acno") and row.get("customer_platform_id") is not None:
                stores.setdefault(str(row["acno"]), []).append(_store(row))
        now = datetime.now(UTC)
        rows = []
        for b in brands:
            acno = str(b.get("acno") or "").strip()
            if not re.fullmatch(r"[A-Z]{2}-\d{1,10}", acno):
                continue
            st = sorted(stores.get(acno, []), key=lambda x: -x["product_count"])
            rows.append(
                {
                    "id": uuid.uuid4(),
                    "source_id": source.id,
                    "external_id": acno,
                    "business_name": (b.get("business_name") or "").strip()[:200] or None,
                    "name": _display_name(b.get("business_name"), st, acno),
                    "stores": st,
                    "store_count": len(st),
                    "product_count": sum(x["product_count"] for x in st),
                    "shipment_count": sum(x["shipment_count"] for x in st),
                    "is_listed": True,
                    "refreshed_at": now,
                }
            )
        for i in range(0, len(rows), 1000):
            stmt = insert(SourceVendor).values(rows[i : i + 1000])
            ex = stmt.excluded
            await self.s.execute(
                stmt.on_conflict_do_update(
                    index_elements=["source_id", "external_id"],
                    set_={
                        c: getattr(ex, c)
                        for c in (
                            "business_name",
                            "name",
                            "stores",
                            "store_count",
                            "product_count",
                            "shipment_count",
                            "is_listed",
                            "refreshed_at",
                        )
                    },
                )
            )
        gone = await self.s.execute(
            update(SourceVendor)
            .where(
                SourceVendor.source_id == source.id, SourceVendor.refreshed_at < now, SourceVendor.is_listed
            )
            .values(is_listed=False)
        )
        source.vendor_count = len(rows)
        source.last_refreshed_at = now
        source.last_refresh_error = None
        await self.s.flush()
        with_products = sum(1 for r in rows if r["product_count"] > 0)
        log.info("source_refreshed", source=source.code, vendors=len(rows), with_products=with_products)
        return {
            "vendors": len(rows),
            "with_stores": sum(1 for r in rows if r["store_count"]),
            "with_products": with_products,
            "unlisted": gone.rowcount or 0,  # type: ignore[attr-defined]
        }

    async def list_vendors(
        self,
        source: VendorSource,
        *,
        q: str | None,
        has_products: bool | None,
        imported: bool | None,
        limit: int,
        offset: int,
    ) -> tuple[list[SourceVendor], int]:
        query = select(SourceVendor).where(SourceVendor.source_id == source.id, SourceVendor.is_listed)
        if q:
            like = f"%{q.strip()}%"
            query = query.where(
                or_(
                    SourceVendor.name.ilike(like),
                    SourceVendor.external_id.ilike(like),
                    SourceVendor.stores.cast(Text).ilike(like),
                )
            )
        if has_products is not None:
            query = query.where((SourceVendor.product_count > 0) == has_products)
        if imported is not None:
            query = query.where(SourceVendor.provider_id.is_not(None) == imported)
        total = await self.s.scalar(select(func.count()).select_from(query.subquery())) or 0
        rows = await self.s.scalars(
            query.order_by(SourceVendor.product_count.desc(), SourceVendor.external_id)
            .limit(limit)
            .offset(offset)
        )
        return list(rows), total

    async def vendor(self, source: VendorSource, vendor_id: uuid.UUID, *, live: bool = False) -> SourceVendor:
        v = await self.s.get(SourceVendor, vendor_id)
        if v is None or v.source_id != source.id:
            raise NotFoundError("Vendor not found")
        if live:  # fresh store list + counts for just this vendor
            client = _client(source)
            try:
                details = await client.brand_details([v.external_id])
            except OrioError as exc:
                raise AppError(f"Couldn't load stores: {exc}") from exc
            finally:
                await client.aclose()
            st = sorted(
                (_store(r) for r in details if str(r.get("acno")) == v.external_id),
                key=lambda x: -x["product_count"],
            )
            v.stores, v.store_count = st, len(st)
            v.product_count = sum(x["product_count"] for x in st)
            v.shipment_count = sum(x["shipment_count"] for x in st)
            v.name = _display_name(v.business_name, st, v.external_id)
            v.refreshed_at = datetime.now(UTC)
            await self.s.flush()
        return v

    # --- Import / stores -----------------------------------------------------------------------
    def _selected(self, v: SourceVendor, store_ids: list[int]) -> list[dict[str, Any]]:
        known = {s["id"]: s for s in v.stores}
        unknown = sorted(set(store_ids) - set(known))
        if unknown:
            raise AppError(f"Stores not found for this vendor: {unknown}")
        return [
            {"id": known[i]["id"], "name": known[i]["name"], "domain": known[i]["domain"]} for i in store_ids
        ]

    async def import_vendor(
        self,
        source: VendorSource,
        vendor_id: uuid.UUID,
        store_ids: list[int],
        *,
        name: str | None,
        delivery_fee: Any,
        user_id: uuid.UUID | None,
    ) -> tuple[Provider, ProviderSyncJob | None]:
        v = await self.vendor(source, vendor_id, live=True)
        if v.provider_id is not None:
            raise ConflictError("Vendor already imported; change its stores instead")
        stores = self._selected(v, store_ids)
        svc = ProviderService(ProviderRepository(self.s))
        code = f"{source.code}_{v.external_id.lower().replace('-', '_')}"[:50]
        out = await svc.create(
            ProviderCreate(
                code=code,
                name=(name or v.name)[:200],
                adapter_key=source.adapter_key,
                allowed_image_domains=IMAGE_DOMAINS.get(source.adapter_key, []),
                delivery_fee=delivery_fee,
                sync_interval_minutes=360,  # no incremental API: full refresh, a few times a day
                full_sync_interval_hours=6,
            )
        )
        await svc.set_credentials(
            out.id,
            {
                "acno": v.external_id,
                "stores": stores,
                "api_base_url": source.api_base_url,
            },
        )
        v.provider_id = out.id
        await self.s.flush()
        job = await svc.start_job(out.id, SyncType.FULL, SyncTrigger.MANUAL, user_id) if stores else None
        provider = await self.s.get(Provider, out.id)
        assert provider is not None
        return provider, job

    async def set_stores(
        self, source: VendorSource, vendor_id: uuid.UUID, store_ids: list[int], user_id: uuid.UUID | None
    ) -> tuple[SourceVendor, ProviderSyncJob | None]:
        """Enable exactly these stores; products of removed stores disappear on the sync started here."""
        v = await self.vendor(source, vendor_id, live=True)
        if v.provider_id is None:
            raise AppError("Import the vendor first")
        stores = self._selected(v, store_ids)
        repo = ProviderRepository(self.s)
        cfg = await repo.get_config(v.provider_id)
        data = decrypt_json(cfg.encrypted_config) if cfg else {}
        data.pop("token", None)  # older imports kept a copy; the adapter now reads .env
        data.update({"stores": stores, "acno": v.external_id})
        await ProviderService(repo).set_credentials(v.provider_id, data)
        job = await ProviderService(repo).start_job(v.provider_id, SyncType.FULL, SyncTrigger.MANUAL, user_id)
        return v, job

    async def enabled_store_ids(self, provider_id: uuid.UUID | None) -> list[int]:
        if provider_id is None:
            return []
        cfg = await ProviderRepository(self.s).get_config(provider_id)
        return [int(s["id"]) for s in (decrypt_json(cfg.encrypted_config).get("stores", []) if cfg else [])]
