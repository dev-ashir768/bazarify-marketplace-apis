"""Home page banners (admin portal): upload, edit, reorder, schedule, replace image, delete."""

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile, status
from pydantic import ValidationError

from app.core.config import get_settings
from app.core.deps import SessionDep, require_permission
from app.core.exceptions import AppError
from app.core.website_cache import BANNERS, notify_website_revalidate
from app.modules.content.models import BannerPlacement
from app.modules.content.schemas import AdminBannerOut, BannerFields, BannerSizeRule, BannerUpdate
from app.modules.content.service import SIZE_RULES, BannerService, to_admin
from app.modules.users.models import User

router = APIRouter(prefix="/admin/banners", tags=["admin: banners"])

CanRead = Annotated[User, Depends(require_permission("catalog:read"))]
CanManage = Annotated[User, Depends(require_permission("catalog:manage"))]


@router.get("/size-rules", response_model=dict[BannerPlacement, BannerSizeRule])
async def banner_size_rules(_: CanRead) -> dict[BannerPlacement, BannerSizeRule]:
    """Minimum size and accepted shape per slot (the portal checks images before uploading)."""
    out: dict[BannerPlacement, BannerSizeRule] = {}
    for p, r in SIZE_RULES.items():
        lo, hi = r.ratio_range
        out[p] = BannerSizeRule(
            min_width=r.min_width, min_height=r.min_height, ratio=r.ratio, min_ratio=lo, max_ratio=hi
        )
    return out


async def _read_upload(file: UploadFile) -> bytes:
    max_mb = get_settings().banner_image_max_mb
    data = await file.read(max_mb * 1024 * 1024 + 1)  # never read more than the limit into memory
    if len(data) > max_mb * 1024 * 1024:
        raise AppError(f"Image larger than {max_mb} MB")
    return data


@router.get("", response_model=list[AdminBannerOut])
async def list_banners(
    _: CanRead, session: SessionDep, placement: BannerPlacement | None = None
) -> list[AdminBannerOut]:
    now = datetime.now(UTC)
    return [to_admin(b, now) for b in await BannerService(session).list_all(placement)]


@router.post("", response_model=AdminBannerOut, status_code=status.HTTP_201_CREATED)
async def create_banner(
    _: CanManage,
    session: SessionDep,
    file: Annotated[UploadFile, File(description="JPEG, PNG or WebP; re-encoded to WebP")],
    title: Annotated[str, Form()],
    alt_text: Annotated[str, Form()],
    placement: Annotated[BannerPlacement, Form()],
    link_url: Annotated[str | None, Form()] = None,
    sort_order: Annotated[int, Form()] = 0,
    is_active: Annotated[bool, Form()] = True,
    starts_at: Annotated[datetime | None, Form()] = None,
    ends_at: Annotated[datetime | None, Form()] = None,
) -> AdminBannerOut:
    try:
        fields = BannerFields(
            title=title, alt_text=alt_text, placement=placement, link_url=link_url,
            sort_order=sort_order, is_active=is_active, starts_at=starts_at, ends_at=ends_at,
        )  # fmt: skip
    except ValidationError as exc:
        raise AppError(exc.errors()[0]["msg"].removeprefix("Value error, ")) from None
    banner = await BannerService(session).create(fields, await _read_upload(file))
    await session.commit()
    notify_website_revalidate([BANNERS])
    return to_admin(banner)


@router.patch("/{banner_id}", response_model=AdminBannerOut)
async def update_banner(
    banner_id: uuid.UUID, data: BannerUpdate, _: CanManage, session: SessionDep
) -> AdminBannerOut:
    banner = await BannerService(session).update(banner_id, data)
    await session.commit()
    notify_website_revalidate([BANNERS])
    return to_admin(banner)


@router.put("/{banner_id}/image", response_model=AdminBannerOut)
async def replace_banner_image(
    banner_id: uuid.UUID,
    _: CanManage,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
    placement: Annotated[BannerPlacement | None, Form(description="Move it to this slot too")] = None,
) -> AdminBannerOut:
    banner = await BannerService(session).replace_image(banner_id, await _read_upload(file), placement)
    await session.commit()
    notify_website_revalidate([BANNERS])
    return to_admin(banner)


@router.delete("/{banner_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_banner(banner_id: uuid.UUID, _: CanManage, session: SessionDep) -> Response:
    await BannerService(session).delete(banner_id)
    await session.commit()
    notify_website_revalidate([BANNERS])
    return Response(status_code=status.HTTP_204_NO_CONTENT)
