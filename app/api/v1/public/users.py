import uuid

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy import select, update

from app.core.deps import CurrentUser, SessionDep
from app.core.exceptions import ConflictError, NotFoundError
from app.core.rate_limit import client_ip, user_rate_limit
from app.modules.users.models import AuthIdentity, User, UserAddress
from app.modules.users.repository import UserRepository
from app.modules.users.schemas import (
    AddressIn,
    AddressOut,
    AddressUpdateIn,
    PasswordChangeIn,
    ProfileUpdateIn,
    TokenPair,
    UserOut,
)
from app.modules.users.service import AuthService, ClientInfo

router = APIRouter(prefix="/users", tags=["users"])

MAX_ADDRESSES = 10


async def _out(session: SessionDep, user: User) -> UserOut:
    providers = list(
        await session.scalars(select(AuthIdentity.provider).where(AuthIdentity.user_id == user.id))
    )
    return UserOut.from_user(user, providers)


@router.get("/profile", response_model=UserOut)
async def get_profile(user: CurrentUser, session: SessionDep) -> UserOut:
    return await _out(session, user)


@router.patch("/profile", response_model=UserOut)
async def update_profile(data: ProfileUpdateIn, user: CurrentUser, session: SessionDep) -> UserOut:
    """Only the fields sent change; `phone` of "" or null removes it."""
    if "full_name" in data.model_fields_set:
        user.full_name = data.full_name
    if "phone" in data.model_fields_set:
        user.phone = data.phone
    await session.flush()
    return await _out(session, user)


@router.post(
    "/password",
    response_model=TokenPair,
    dependencies=[Depends(user_rate_limit("users:password", limit=5, window_s=3600))],
)
async def change_password(
    data: PasswordChangeIn, request: Request, user: CurrentUser, session: SessionDep
) -> TokenPair:
    """Changes the password (or sets the first one for a Google sign-up) and signs out every other
    device. Returns new tokens for this one."""
    return await AuthService(UserRepository(session)).change_password(
        user,
        data.current_password,
        data.new_password,
        ClientInfo(ip=client_ip(request), user_agent=request.headers.get("user-agent")),
    )


# ---- saved delivery addresses ------------------------------------------------------------------


async def _own_address(session: SessionDep, user: User, address_id: uuid.UUID) -> UserAddress:
    address = await session.scalar(
        select(UserAddress).where(UserAddress.id == address_id, UserAddress.user_id == user.id)
    )
    if address is None:
        raise NotFoundError("Address not found")
    return address


async def _clear_default(session: SessionDep, user: User) -> None:
    await session.execute(
        update(UserAddress)
        .where(UserAddress.user_id == user.id, UserAddress.is_default.is_(True))
        .values(is_default=False)
    )


@router.get("/addresses", response_model=list[AddressOut])
async def list_addresses(user: CurrentUser, session: SessionDep) -> list[UserAddress]:
    rows = await session.scalars(
        select(UserAddress)
        .where(UserAddress.user_id == user.id)
        .order_by(UserAddress.is_default.desc(), UserAddress.created_at.desc())
    )
    return list(rows)


@router.post("/addresses", response_model=AddressOut, status_code=status.HTTP_201_CREATED)
async def add_address(data: AddressIn, user: CurrentUser, session: SessionDep) -> UserAddress:
    existing = list(await session.scalars(select(UserAddress.id).where(UserAddress.user_id == user.id)))
    if len(existing) >= MAX_ADDRESSES:
        raise ConflictError(f"You can save up to {MAX_ADDRESSES} addresses; remove one first")
    make_default = data.is_default or not existing  # the first address is the default
    if make_default:
        await _clear_default(session, user)
    address = UserAddress(user_id=user.id, **data.model_dump(exclude={"is_default"}), is_default=make_default)
    session.add(address)
    await session.flush()
    return address


@router.patch("/addresses/{address_id}", response_model=AddressOut)
async def update_address(
    address_id: uuid.UUID, data: AddressUpdateIn, user: CurrentUser, session: SessionDep
) -> UserAddress:
    address = await _own_address(session, user, address_id)
    changes = data.model_dump(exclude_unset=True)
    make_default = changes.pop("is_default", None)
    for field, value in changes.items():
        if value is None and field in {"name", "phone", "address_line", "city"}:
            continue  # required fields can't be blanked
        setattr(address, field, value)
    if make_default is True and not address.is_default:
        await _clear_default(session, user)
        address.is_default = True
    await session.flush()
    return address


@router.delete("/addresses/{address_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_address(address_id: uuid.UUID, user: CurrentUser, session: SessionDep) -> Response:
    address = await _own_address(session, user, address_id)
    was_default = address.is_default
    await session.delete(address)
    await session.flush()
    if was_default:  # keep a default whenever any address remains: the newest one
        newest = await session.scalar(
            select(UserAddress)
            .where(UserAddress.user_id == user.id)
            .order_by(UserAddress.created_at.desc())
            .limit(1)
        )
        if newest:
            newest.is_default = True
    return Response(status_code=status.HTTP_204_NO_CONTENT)
