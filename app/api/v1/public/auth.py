from fastapi import APIRouter, Depends, Request, Response, status

from app.core.deps import CurrentUser, SessionDep
from app.core.rate_limit import client_ip, enforce, ip_rate_limit
from app.modules.notifications.tasks import kick as kick_email
from app.modules.users.repository import UserRepository
from app.modules.users.schemas import (
    ForgotPasswordIn,
    GoogleLoginIn,
    LoginIn,
    RefreshIn,
    RegisterIn,
    ResetPasswordIn,
    TokenPair,
    UserOut,
)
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
    return UserOut.from_user(user)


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
    "/google",
    response_model=TokenPair,
    dependencies=[Depends(ip_rate_limit("auth:google", limit=30, window_s=FIFTEEN_MIN))],
)
async def google_login(data: GoogleLoginIn, request: Request, session: SessionDep) -> TokenPair:
    """ "Continue with Google": send the ID token the Google button returned. Creates the shopper
    account on first use, links it to an existing one with the same (verified) email, and returns
    our own tokens. Staff accounts are refused: they use their password on the portal."""
    return await _service(session).login_with_google(data.credential, data.nonce, _client(request))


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


@router.post(
    "/forgot-password",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(ip_rate_limit("auth:forgot:ip", limit=10, window_s=3600))],
)
async def forgot_password(data: ForgotPasswordIn, session: SessionDep) -> dict[str, str]:
    """Emails a reset link (valid 30 minutes) if the account exists. Same answer either way."""
    await enforce("auth:forgot:email", data.email.lower(), limit=3, window_s=3600)
    queued = await _service(session).request_password_reset(data.email)
    await session.commit()
    if queued:
        kick_email()
    return {"status": "If an account exists for this email, a reset link has been sent."}


@router.post("/reset-password", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password(data: ResetPasswordIn, session: SessionDep) -> Response:
    """Sets the new password and signs out every device."""
    await _service(session).reset_password(data.token, data.new_password)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
