import uuid

from pydantic import BaseModel, ConfigDict, Field

KEY = r"^[a-z][a-z0-9_.-]{1,63}$"


class MenuIn(BaseModel):
    key: str = Field(pattern=KEY)
    title: str = Field(min_length=1, max_length=100)
    icon: str | None = Field(default=None, max_length=50)
    path: str | None = Field(default=None, max_length=200, pattern=r"^/")
    permission_code: str | None = None
    parent_id: uuid.UUID | None = None
    sort_order: int = 0
    is_active: bool = True


class MenuUpdate(BaseModel):
    """Only the fields sent are changed (send `parent_id: null` to move to the top level)."""

    key: str | None = Field(default=None, pattern=KEY)
    title: str | None = Field(default=None, min_length=1, max_length=100)
    icon: str | None = Field(default=None, max_length=50)
    path: str | None = Field(default=None, max_length=200, pattern=r"^/")
    permission_code: str | None = None
    parent_id: uuid.UUID | None = None
    sort_order: int | None = None
    is_active: bool | None = None


class MenuOrderItem(BaseModel):
    id: uuid.UUID
    parent_id: uuid.UUID | None
    sort_order: int


class MenuNode(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    key: str
    title: str
    icon: str | None
    path: str | None
    permission_code: str | None
    sort_order: int
    is_active: bool
    children: list["MenuNode"] = Field(default_factory=list)


class PortalMe(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str | None
    roles: list[str]
    is_super_admin: bool
    permissions: list[str]
    menus: list[MenuNode]
