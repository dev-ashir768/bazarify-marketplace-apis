"""Portal session info + backend-driven navigation menus."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy import select

from app.core.deps import CurrentUser, SessionDep, require_permission
from app.core.exceptions import PermissionDeniedError
from app.modules.menus.schemas import MenuIn, MenuNode, MenuOrderItem, MenuUpdate, PortalMe
from app.modules.menus.service import MenuService
from app.modules.users.models import Permission, User

router = APIRouter(prefix="/admin", tags=["admin: menus"])

CanManageMenus = Annotated[User, Depends(require_permission("menus:manage"))]


@router.get("/me", response_model=PortalMe)
async def portal_me(user: CurrentUser, session: SessionDep) -> PortalMe:
    """Call after login: who am I, what may I do, and the menu tree to draw.

    Customers (no portal permissions) get 403, so the portal can show "no access".
    """
    if not user.is_super_admin and not user.permission_codes:
        raise PermissionDeniedError("No portal access")
    perms = (
        sorted(await session.scalars(select(Permission.code)))
        if user.is_super_admin
        else sorted(user.permission_codes)
    )
    return PortalMe(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        roles=sorted(r.name for r in user.roles),
        is_super_admin=user.is_super_admin,
        permissions=perms,
        menus=await MenuService(session).tree(user),
    )


@router.get("/menus", response_model=list[MenuNode])
async def list_menus(_: CanManageMenus, session: SessionDep) -> list[MenuNode]:
    """Full tree including inactive items (menu editor)."""
    return await MenuService(session).tree()


@router.post("/menus", response_model=MenuNode, status_code=status.HTTP_201_CREATED)
async def create_menu(data: MenuIn, _: CanManageMenus, session: SessionDep) -> MenuNode:
    return MenuNode.model_validate(await MenuService(session).create(data))


@router.patch("/menus/{menu_id}", response_model=MenuNode)
async def update_menu(
    menu_id: uuid.UUID, data: MenuUpdate, _: CanManageMenus, session: SessionDep
) -> MenuNode:
    return MenuNode.model_validate(await MenuService(session).update(menu_id, data))


@router.put("/menus/order", status_code=status.HTTP_204_NO_CONTENT)
async def reorder_menus(items: list[MenuOrderItem], _: CanManageMenus, session: SessionDep) -> None:
    await MenuService(session).reorder(items)


@router.delete("/menus/{menu_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_menu(menu_id: uuid.UUID, _: CanManageMenus, session: SessionDep) -> None:
    """Deletes the item and everything under it."""
    await MenuService(session).delete(menu_id)
