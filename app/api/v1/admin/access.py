"""Users, roles and permissions administration (SRS 14 RBAC) + audit log viewer."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func, or_, select

from app.core.deps import SessionDep, require_permission
from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.modules.audit.models import AuditLog
from app.modules.users.models import Permission, Role, User

router = APIRouter(prefix="/admin", tags=["admin: access & audit"])

CanManageUsers = Annotated[User, Depends(require_permission("users:manage"))]
CanReadAudit = Annotated[User, Depends(require_permission("audit:read"))]


class PermissionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    description: str | None


class RoleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    permissions: list[PermissionOut]


class RoleIn(BaseModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{2,49}$")
    permission_codes: list[str] = Field(default_factory=list)


class RolePermissionsIn(BaseModel):
    permission_codes: list[str]


class AdminUserOut(BaseModel):
    id: uuid.UUID
    email: EmailStr
    full_name: str | None
    is_active: bool
    roles: list[str]
    created_at: datetime


class UserUpdateIn(BaseModel):
    is_active: bool | None = None
    roles: list[str] | None = None


class AuditLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    actor_id: uuid.UUID | None
    actor_email: str | None
    action: str
    resource_type: str | None
    resource_id: str | None
    status_code: int
    ip: str | None
    changes: dict[str, object] | None
    created_at: datetime


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int


def _user_out(u: User) -> AdminUserOut:
    return AdminUserOut(
        id=u.id,
        email=u.email,
        full_name=u.full_name,
        is_active=u.is_active,
        roles=sorted(r.name for r in u.roles),
        created_at=u.created_at,
    )


async def _permissions(session: SessionDep, codes: list[str]) -> list[Permission]:
    perms = list(await session.scalars(select(Permission).where(Permission.code.in_(set(codes)))))
    missing = set(codes) - {p.code for p in perms}
    if missing:
        raise AppError(f"Unknown permissions: {sorted(missing)}")
    return perms


@router.get("/permissions", response_model=list[PermissionOut])
async def list_permissions(_: CanManageUsers, session: SessionDep) -> list[PermissionOut]:
    return [
        PermissionOut.model_validate(p)
        for p in await session.scalars(select(Permission).order_by(Permission.code))
    ]


@router.get("/roles", response_model=list[RoleOut])
async def list_roles(_: CanManageUsers, session: SessionDep) -> list[RoleOut]:
    return [RoleOut.model_validate(r) for r in await session.scalars(select(Role).order_by(Role.name))]


@router.post("/roles", response_model=RoleOut, status_code=status.HTTP_201_CREATED)
async def create_role(data: RoleIn, _: CanManageUsers, session: SessionDep) -> RoleOut:
    if await session.scalar(select(Role).where(Role.name == data.name)):
        raise ConflictError("Role already exists")
    role = Role(name=data.name, permissions=await _permissions(session, data.permission_codes))
    session.add(role)
    await session.flush()
    return RoleOut.model_validate(role)


@router.put("/roles/{role_id}/permissions", response_model=RoleOut)
async def set_role_permissions(
    role_id: uuid.UUID, data: RolePermissionsIn, _: CanManageUsers, session: SessionDep
) -> RoleOut:
    role = await session.get(Role, role_id)
    if not role:
        raise NotFoundError("Role not found")
    if role.name == "admin":
        raise AppError("The admin role always has every permission")
    role.permissions = await _permissions(session, data.permission_codes)
    await session.flush()
    return RoleOut.model_validate(role)


@router.get("/users", response_model=Page[AdminUserOut])
async def list_users(
    _: CanManageUsers,
    session: SessionDep,
    q: str | None = None,
    role: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[AdminUserOut]:
    query = select(User)
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(User.email.ilike(like), User.full_name.ilike(like)))
    if role:
        query = query.where(User.roles.any(Role.name == role))
    total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = await session.scalars(query.order_by(User.created_at.desc()).limit(limit).offset(offset))
    return Page(items=[_user_out(u) for u in rows], total=total, limit=limit, offset=offset)


@router.patch("/users/{user_id}", response_model=AdminUserOut)
async def update_user(
    user_id: uuid.UUID, data: UserUpdateIn, admin: CanManageUsers, session: SessionDep
) -> AdminUserOut:
    user = await session.get(User, user_id)
    if not user:
        raise NotFoundError("User not found")
    if user.id == admin.id and (
        data.is_active is False or (data.roles is not None and "admin" not in data.roles)
    ):
        raise AppError("You can't deactivate yourself or remove your own admin role")
    if data.is_active is not None:
        user.is_active = data.is_active
    if data.roles is not None:
        roles = list(await session.scalars(select(Role).where(Role.name.in_(set(data.roles)))))
        missing = set(data.roles) - {r.name for r in roles}
        if missing:
            raise AppError(f"Unknown roles: {sorted(missing)}")
        user.roles = roles
    await session.flush()
    return _user_out(user)


@router.get("/audit-logs", response_model=Page[AuditLogOut])
async def list_audit_logs(
    _: CanReadAudit,
    session: SessionDep,
    actor_id: uuid.UUID | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[AuditLogOut]:
    q = select(AuditLog)
    if actor_id:
        q = q.where(AuditLog.actor_id == actor_id)
    if resource_type:
        q = q.where(AuditLog.resource_type == resource_type)
    if resource_id:
        q = q.where(AuditLog.resource_id == resource_id)
    if since:
        q = q.where(AuditLog.created_at >= since)
    if until:
        q = q.where(AuditLog.created_at < until)
    total = await session.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = await session.scalars(q.order_by(AuditLog.id.desc()).limit(limit).offset(offset))
    return Page(items=[AuditLogOut.model_validate(r) for r in rows], total=total, limit=limit, offset=offset)
