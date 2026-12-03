import uuid
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.modules.menus.models import Menu
from app.modules.menus.schemas import MenuIn, MenuNode, MenuOrderItem, MenuUpdate
from app.modules.users.models import Permission, User


def build_tree(items: list[Menu], user: User | None = None) -> list[MenuNode]:
    """Nested tree sorted by sort_order/title. With `user`: only what they may see."""
    children: dict[uuid.UUID | None, list[Menu]] = defaultdict(list)
    for m in items:
        children[m.parent_id].append(m)

    def visible(m: Menu) -> bool:
        if user is None:
            return True
        return m.is_active and (m.permission_code is None or user.has_permission(m.permission_code))

    def walk(parent: uuid.UUID | None) -> list[MenuNode]:
        out = []
        for m in sorted(children[parent], key=lambda x: (x.sort_order, x.title)):
            if not visible(m):
                continue  # hidden parent hides its whole subtree
            kids = walk(m.id)
            if user is not None and m.path is None and not kids:
                continue  # empty group
            node = MenuNode.model_validate(m)
            node.children = kids
            out.append(node)
        return out

    return walk(None)


class MenuService:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def all(self) -> list[Menu]:
        return list(await self.s.scalars(select(Menu)))

    async def tree(self, user: User | None = None) -> list[MenuNode]:
        return build_tree(await self.all(), user)

    async def _check_permission(self, code: str | None) -> None:
        if code and not await self.s.scalar(select(Permission.id).where(Permission.code == code)):
            raise AppError(f"Unknown permission: {code}")

    async def _check_parent(self, menu_id: uuid.UUID | None, parent_id: uuid.UUID | None) -> None:
        """Parent must exist and must not be the item itself or one of its descendants."""
        if parent_id is None:
            return
        parents = {m.id: m.parent_id for m in await self.all()}
        if parent_id not in parents:
            raise AppError("Parent menu not found")
        cur: uuid.UUID | None = parent_id
        while cur is not None:
            if cur == menu_id:
                raise AppError("A menu can't be placed inside itself")
            cur = parents.get(cur)

    async def _save(self) -> None:
        try:
            async with self.s.begin_nested():
                await self.s.flush()
        except IntegrityError:
            raise ConflictError("A menu with this key already exists") from None

    async def create(self, data: MenuIn) -> Menu:
        await self._check_permission(data.permission_code)
        await self._check_parent(None, data.parent_id)
        menu = Menu(id=uuid.uuid4(), **data.model_dump())
        self.s.add(menu)
        await self._save()
        return menu

    async def update(self, menu_id: uuid.UUID, data: MenuUpdate) -> Menu:
        menu = await self.s.get(Menu, menu_id)
        if menu is None:
            raise NotFoundError("Menu not found")
        changes = data.model_dump(exclude_unset=True)
        for required in ("key", "title", "sort_order", "is_active"):
            if required in changes and changes[required] is None:
                raise AppError(f"{required} can't be empty")
        if "permission_code" in changes:
            await self._check_permission(changes["permission_code"])
        if "parent_id" in changes:
            await self._check_parent(menu.id, changes["parent_id"])
        for k, v in changes.items():
            setattr(menu, k, v)
        await self._save()
        return menu

    async def delete(self, menu_id: uuid.UUID) -> None:
        menu = await self.s.get(Menu, menu_id)
        if menu is None:
            raise NotFoundError("Menu not found")
        await self.s.delete(menu)  # children go with it (ON DELETE CASCADE)
        await self.s.flush()

    async def reorder(self, items: list[MenuOrderItem]) -> None:
        """Drag-and-drop save: new parent + position for many items at once."""
        menus = {m.id: m for m in await self.all()}
        for it in items:
            if it.id not in menus:
                raise NotFoundError(f"Menu not found: {it.id}")
            if it.parent_id is not None and it.parent_id not in menus:
                raise AppError("Parent menu not found")
        for it in items:
            menus[it.id].parent_id, menus[it.id].sort_order = it.parent_id, it.sort_order
        # Reject cycles in the final layout.
        for m in menus.values():
            seen, cur = set(), m.parent_id
            while cur is not None:
                if cur == m.id or cur in seen:
                    raise AppError("A menu can't be placed inside itself")
                seen.add(cur)
                cur = menus[cur].parent_id
        await self.s.flush()
