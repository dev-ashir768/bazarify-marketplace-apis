from fastapi import APIRouter, status

from app.core.deps import SessionDep
from app.modules.users.repository import UserRepository
from app.modules.users.schemas import LoginIn, RefreshIn, RegisterIn, TokenPair, UserOut
from app.modules.users.service import AuthService

router = APIRouter(prefix="/auth", tags=["auth"])


def _service(session: SessionDep) -> AuthService:
    return AuthService(UserRepository(session))


@router.post("/register", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def register(data: RegisterIn, session: SessionDep) -> UserOut:
    user = await _service(session).register(data)
    return UserOut(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        is_active=user.is_active,
        roles=[r.name for r in user.roles],
    )


@router.post("/login", response_model=TokenPair)
async def login(data: LoginIn, session: SessionDep) -> TokenPair:
    return await _service(session).login(data.email, data.password)


@router.post("/refresh", response_model=TokenPair)
async def refresh(data: RefreshIn, session: SessionDep) -> TokenPair:
    return await _service(session).refresh(data.refresh_token)
