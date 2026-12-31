"""Users, roles and permissions administration (SRS 14 RBAC) + audit log viewer.

Rules
- `super_admin` has every permission, always; it can't be edited or deleted, and only a
  super_admin can give or take it. The last active super_admin can't be removed or deactivated.
- Roles are created by whoever has `roles:manage` (normally only super_admin): e.g. admin, pm.
- No escalation: you can only grant permissions you have yourself, and only assign/remove
  roles (or edit roles) whose permissions are all within yours.
"""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func, or_, select

from app.core.deps import SessionDep, require_permission
from app.core.exceptions import AppError, ConflictError, NotFoundError, PermissionDeniedError
from app.modules.audit.models import AuditLog
from app.modules.notifications.tasks import kick as kick_email
from app.modules.users.models import CUSTOMER, SUPER_ADMIN, SYSTEM_ROLES, Permission, Role, User
from app.modules.users.repository import UserRepository
from app.modules.users.service import AuthService

router = APIRouter(prefix="/admin", tags=["admin: access & audit"])

CanManageUsers = Annotated[User, Depends(require_permission("users:manage"))]
CanManageRoles = Annotated[User, Depends(require_permission("roles:manage"))]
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


class RoleUpdateIn(BaseModel):
    name: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{2,49}$")
    permission_codes: list[str] | None = None


class AdminUserOut(BaseModel):
    id: uuid.UUID
    email: str  # output: stored value as-is (input models validate)
    full_name: str | None
    is_active: bool
    roles: list[str]
    created_at: datetime


class StaffInviteIn(BaseModel):
    email: EmailStr
    full_name: str | None = Field(default=None, max_length=200)
    roles: list[str] = Field(min_length=1)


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


async def _permissions(session: SessionDep, codes: list[str], actor: User) -> list[Permission]:
    perms = list(await session.scalars(select(Permission).where(Permission.code.in_(set(codes)))))
    missing = set(codes) - {p.code for p in perms}
    if missing:
        raise AppError(f"Unknown permissions: {sorted(missing)}")
    beyond = {p.code for p in perms if not actor.has_permission(p.code)}
    if beyond:
        raise PermissionDeniedError(f"You can't grant permissions you don't have: {sorted(beyond)}")
    return perms


def _can_handle_role(actor: User, role: Role) -> bool:
    """May `actor` assign/remove/edit this role? (never escalates beyond their own access)"""
    if actor.is_super_admin:
        return True
    if role.name == SUPER_ADMIN:
        return False
    return all(actor.has_permission(p.code) for p in role.permissions)


async def _editable_role(session: SessionDep, role_id: uuid.UUID, actor: User) -> Role:
    role = await session.get(Role, role_id)
    if not role:
        raise NotFoundError("Role not found")
    if role.name in SYSTEM_ROLES:
        raise AppError(f"The {role.name} role is built in and can't be changed")
    if not _can_handle_role(actor, role):
        raise PermissionDeniedError("This role has permissions you don't have")
    return role


async def _active_super_admins(session: SessionDep) -> int:
    return (
        await session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.is_active.is_(True), User.roles.any(Role.name == SUPER_ADMIN))
        )
        or 0
    )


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
async def create_role(data: RoleIn, actor: CanManageRoles, session: SessionDep) -> RoleOut:
    if data.name in SYSTEM_ROLES:
        raise AppError(f"{data.name} is a built-in role")
    if await session.scalar(select(Role).where(Role.name == data.name)):
        raise ConflictError("Role already exists")
    role = Role(name=data.name, permissions=await _permissions(session, data.permission_codes, actor))
    session.add(role)
    await session.flush()
    return RoleOut.model_validate(role)


@router.put("/roles/{role_id}/permissions", response_model=RoleOut)
async def set_role_permissions(
    role_id: uuid.UUID, data: RolePermissionsIn, actor: CanManageRoles, session: SessionDep
) -> RoleOut:
    role = await _editable_role(session, role_id, actor)
    role.permissions = await _permissions(session, data.permission_codes, actor)
    await session.flush()
    return RoleOut.model_validate(role)


@router.patch("/roles/{role_id}", response_model=RoleOut)
async def update_role(
    role_id: uuid.UUID, data: RoleUpdateIn, actor: CanManageRoles, session: SessionDep
) -> RoleOut:
    role = await _editable_role(session, role_id, actor)
    if data.name and data.name != role.name:
        if data.name in SYSTEM_ROLES or await session.scalar(select(Role.id).where(Role.name == data.name)):
            raise ConflictError("Role name already in use")
        role.name = data.name
    if data.permission_codes is not None:
        role.permissions = await _permissions(session, data.permission_codes, actor)
    await session.flush()
    return RoleOut.model_validate(role)


@router.delete("/roles/{role_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_role(role_id: uuid.UUID, actor: CanManageRoles, session: SessionDep) -> None:
    """Users holding the role simply lose it (and whatever it allowed)."""
    role = await _editable_role(session, role_id, actor)
    await session.delete(role)
    await session.flush()


@router.get("/users", response_model=Page[AdminUserOut])
async def list_users(
    _: CanManageUsers,
    session: SessionDep,
    q: str | None = None,
    role: str | None = None,
    is_active: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[AdminUserOut]:
    query = select(User).where(User.roles.any(Role.name != CUSTOMER))  # shoppers are under /admin/customers
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(User.email.ilike(like), User.full_name.ilike(like)))
    if role:
        query = query.where(User.roles.any(Role.name == role))
    if is_active is not None:
        query = query.where(User.is_active.is_(is_active))
    total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = await session.scalars(query.order_by(User.created_at.desc()).limit(limit).offset(offset))
    return Page(items=[_user_out(u) for u in rows], total=total, limit=limit, offset=offset)


async def _assignable_roles(session: SessionDep, names: list[str], admin: User) -> list[Role]:
    roles = list(await session.scalars(select(Role).where(Role.name.in_(set(names)))))
    missing = set(names) - {r.name for r in roles}
    if missing:
        raise AppError(f"Unknown roles: {sorted(missing)}")
    denied = sorted(r.name for r in roles if not _can_handle_role(admin, r))
    if denied:
        raise PermissionDeniedError(f"You can't assign these roles: {denied}")
    return roles


@router.post("/users", response_model=AdminUserOut, status_code=status.HTTP_201_CREATED)
async def invite_staff(data: StaffInviteIn, admin: CanManageUsers, session: SessionDep) -> AdminUserOut:
    """Create a portal user with roles; they get an email to set their password (7 days)."""
    if not admin.has_permission("roles:manage"):
        raise PermissionDeniedError("Missing permission: roles:manage")
    roles = await _assignable_roles(session, data.roles, admin)
    user = await AuthService(UserRepository(session)).create_staff(data.email, data.full_name, roles, admin)
    out = _user_out(user)
    await session.commit()
    kick_email()
    return out


@router.post("/users/{user_id}/invite", status_code=status.HTTP_202_ACCEPTED)
async def resend_invite(user_id: uuid.UUID, admin: CanManageUsers, session: SessionDep) -> dict[str, str]:
    """Send a fresh set-password link (e.g. the first one expired). Older links stop working."""
    user = await session.get(User, user_id)
    if not user or not user.is_active:
        raise NotFoundError("User not found")
    if user.is_super_admin and not admin.is_super_admin:
        raise PermissionDeniedError("Only a super admin can change a super admin")
    await AuthService(UserRepository(session)).send_staff_invite(user, admin)
    await session.commit()
    kick_email()
    return {"status": "sent"}


@router.patch("/users/{user_id}", response_model=AdminUserOut)
async def update_user(
    user_id: uuid.UUID, data: UserUpdateIn, admin: CanManageUsers, session: SessionDep
) -> AdminUserOut:
    user = await session.get(User, user_id)
    if not user:
        raise NotFoundError("User not found")
    if user.is_super_admin and not admin.is_super_admin:
        raise PermissionDeniedError("Only a super admin can change a super admin")
    if user.id == admin.id and data.is_active is False:
        raise AppError("You can't deactivate yourself")
    if data.roles is not None:
        if not admin.has_permission("roles:manage"):
            raise PermissionDeniedError("Missing permission: roles:manage")
        roles = list(await session.scalars(select(Role).where(Role.name.in_(set(data.roles)))))
        missing = set(data.roles) - {r.name for r in roles}
        if missing:
            raise AppError(f"Unknown roles: {sorted(missing)}")
        current = {r.name: r for r in user.roles}
        new = {r.name: r for r in roles}
        changed = [r for n, r in (current | new).items() if (n in current) != (n in new)]
        denied = sorted(r.name for r in changed if not _can_handle_role(admin, r))
        if denied:
            raise PermissionDeniedError(f"You can't assign or remove these roles: {denied}")
        if user.id == admin.id and SUPER_ADMIN in current and SUPER_ADMIN not in new:
            raise AppError("You can't remove your own super admin role")
    losing_super = user.is_super_admin and (
        data.is_active is False or (data.roles is not None and SUPER_ADMIN not in data.roles)
    )
    if losing_super and user.is_active and await _active_super_admins(session) <= 1:
        raise AppError("At least one active super admin must remain")
    if data.is_active is not None:
        user.is_active = data.is_active
    if data.roles is not None:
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
