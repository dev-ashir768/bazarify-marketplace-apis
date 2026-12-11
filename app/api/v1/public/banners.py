"""Home page banners for the storefront."""

import uuid

from fastapi import APIRouter, Response
from fastapi.responses import FileResponse

from app.core.deps import SessionDep
from app.core.exceptions import NotFoundError
from app.modules.content.models import Banner
from app.modules.content.schemas import StorefrontBanners
from app.modules.content.service import BannerService, get_banner_storage

router = APIRouter(tags=["banners"])


@router.get("/banners", response_model=StorefrontBanners)
async def storefront_banners(session: SessionDep, response: Response) -> StorefrontBanners:
    """Active banners inside their schedule, grouped by placement and ordered."""
    response.headers["Cache-Control"] = "public, max-age=60"
    return await BannerService(session).storefront()


@router.get("/banners/images/{banner_id}", response_class=Response)
async def banner_image(banner_id: uuid.UUID, session: SessionDep) -> Response:
    # Served for inactive banners too, so the portal can preview them; ids are unguessable and
    # the image says nothing the live site wouldn't. URLs carry ?v=<hash>, so cache for long.
    b = await session.get(Banner, banner_id)
    if b is None:
        raise NotFoundError("Image not found")
    storage = get_banner_storage()
    headers = {"Cache-Control": "public, max-age=31536000, immutable", "ETag": f'"{b.storage_key}"'}
    path = storage.local_path(b.storage_key)
    if path is not None and path.is_file():
        return FileResponse(path, media_type="image/webp", headers=headers)
    data = await storage.get(b.storage_key)
    if data is None:
        raise NotFoundError("Image not found")
    return Response(data, media_type="image/webp", headers=headers)
