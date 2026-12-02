"""Shared FastAPI dependencies: DB session, current user, permission guard."""

import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.exceptions import AuthenticationError, PermissionDeniedError
from app.core.security import decode_token
from app.modules.users.models import User
from app.modules.users.repository import UserRepository

SessionDep = Annotated[AsyncSession, Depends(get_session)]
_bearer = HTTPBearer(auto_error=False)


async def get_current_user(
    session: SessionDep,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> User:
    if creds is None:
        raise AuthenticationError("Not authenticated")
    try:
        payload = decode_token(creds.credentials, "access")
    except jwt.PyJWTError as exc:
        raise AuthenticationError("Invalid or expired token") from exc
    user = await UserRepository(session).get(uuid.UUID(payload["sub"]))
    if not user or not user.is_active:
        raise AuthenticationError("Invalid or expired token")
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_permission(code: str) -> Callable[[User], Awaitable[User]]:
    async def _guard(user: CurrentUser) -> User:
        if "admin" not in {r.name for r in user.roles} and code not in user.permission_codes:
            raise PermissionDeniedError(f"Missing permission: {code}")
        return user

    return _guard
