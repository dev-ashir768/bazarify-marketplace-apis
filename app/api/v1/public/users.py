from fastapi import APIRouter

from app.core.deps import CurrentUser, SessionDep
from app.modules.users.models import User
from app.modules.users.schemas import ProfileUpdateIn, UserOut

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
