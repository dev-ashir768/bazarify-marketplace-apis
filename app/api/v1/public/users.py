from fastapi import APIRouter, Depends, Request

from app.core.deps import CurrentUser, SessionDep
from app.core.rate_limit import client_ip, user_rate_limit
from app.modules.users.models import User
from app.modules.users.repository import UserRepository
from app.modules.users.schemas import PasswordChangeIn, ProfileUpdateIn, TokenPair, UserOut
from app.modules.users.service import AuthService, ClientInfo

router = APIRouter(prefix="/users", tags=["users"])


def _out(user: User) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        is_active=user.is_active,
        roles=[r.name for r in user.roles],
    )


@router.get("/profile", response_model=UserOut)
async def get_profile(user: CurrentUser) -> UserOut:
    return _out(user)


@router.patch("/profile", response_model=UserOut)
async def update_profile(data: ProfileUpdateIn, user: CurrentUser, session: SessionDep) -> UserOut:
    if data.full_name is not None:
        user.full_name = data.full_name
    await session.flush()
    return _out(user)


@router.post(
    "/password",
    response_model=TokenPair,
    dependencies=[Depends(user_rate_limit("users:password", limit=5, window_s=3600))],
)
async def change_password(
    data: PasswordChangeIn, request: Request, user: CurrentUser, session: SessionDep
) -> TokenPair:
    """Changes the password and signs out every other device. Returns new tokens for this one."""
    return await AuthService(UserRepository(session)).change_password(
        user,
        data.current_password,
        data.new_password,
        ClientInfo(ip=client_ip(request), user_agent=request.headers.get("user-agent")),
    )
