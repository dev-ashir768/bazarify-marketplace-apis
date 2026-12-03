"""Portal navigation, served by the backend.

A menu item is visible to a user when it is active and the user has its `permission_code`
(no permission = visible to every portal user). Items can nest to any depth via `parent_id`;
a group (no `path`) with no visible children is hidden. Hiding a menu is only presentation:
every API endpoint still checks permissions itself.
"""

import uuid

from sqlalchemy import Boolean, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin


class Menu(TimestampMixin, Base):
    __tablename__ = "menus"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("menus.id", ondelete="CASCADE"), index=True
    )
    key: Mapped[str] = mapped_column(String(64), unique=True)  # stable id for the frontend
    title: Mapped[str] = mapped_column(String(100))
    icon: Mapped[str | None] = mapped_column(String(50))
    path: Mapped[str | None] = mapped_column(String(200))  # portal route; None = group only
    permission_code: Mapped[str | None] = mapped_column(
        ForeignKey("permissions.code", ondelete="SET NULL", onupdate="CASCADE")
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
