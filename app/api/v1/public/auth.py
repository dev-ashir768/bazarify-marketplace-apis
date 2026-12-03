from fastapi import APIRouter, Depends, Request, Response, status

from app.core.deps import CurrentUser, SessionDep
from app.core.rate_limit import client_ip, enforce, ip_rate_limit
from app.modules.users.repository import UserRepository
from app.modules.users.schemas import LoginIn, RefreshIn, RegisterIn, TokenPair, UserOut
from app.modules.users.service import AuthService, ClientInfo

router = APIRouter(prefix="/auth", tags=["auth"])

FIFTEEN_MIN = 15 * 60


def _service(session: SessionDep) -> AuthService:
    return AuthService(UserRepository(session))


def _client(request: Request) -> ClientInfo:
    return ClientInfo(ip=client_ip(request), user_agent=request.headers.get("user-agent"))


@router.post(
    "/register",
    response_model=UserOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(ip_rate_limit("auth:register", limit=10, window_s=3600))],
)
async def register(data: RegisterIn, session: SessionDep) -> UserOut:
    user = await _service(session).register(data)
    return UserOut(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        is_active=user.is_active,
        roles=[r.name for r in user.roles],
    )


@router.post(
    "/login",
    response_model=TokenPair,
    dependencies=[Depends(ip_rate_limit("auth:login:ip", limit=30, window_s=FIFTEEN_MIN))],
)
async def login(data: LoginIn, request: Request, session: SessionDep) -> TokenPair:
    # Per-account limit too: stops slow password guessing against one email from many IPs.
    await enforce("auth:login:email", data.email.lower(), limit=10, window_s=FIFTEEN_MIN)
    return await _service(session).login(data.email, data.password, _client(request))


@router.post(
    "/refresh",
    response_model=TokenPair,
    dependencies=[Depends(ip_rate_limit("auth:refresh", limit=300, window_s=3600))],
)
async def refresh(data: RefreshIn, request: Request, session: SessionDep) -> TokenPair:
    """Rotates the refresh token: always store the new one; the old one stops working."""
    return await _service(session).refresh(data.refresh_token, _client(request))


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(data: RefreshIn, session: SessionDep) -> Response:
    """Ends this session. The access token expires on its own within minutes."""
    await _service(session).logout(data.refresh_token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT)
async def logout_all(user: CurrentUser, session: SessionDep) -> Response:
    """Ends every session of the current user (e.g. after a lost phone)."""
    await _service(session).logout_all(user.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
