import uuid

import jwt

from app.core.exceptions import AuthenticationError, ConflictError
from app.core.security import create_token, decode_token, hash_password, verify_password
from app.modules.users.models import User
from app.modules.users.repository import UserRepository
from app.modules.users.schemas import RegisterIn, TokenPair

DEFAULT_ROLE = "customer"


class AuthService:
    def __init__(self, repo: UserRepository) -> None:
        self.repo = repo

    async def register(self, data: RegisterIn) -> User:
        email = data.email.lower()
        if await self.repo.get_by_email(email):
            raise ConflictError("Email already registered")
        user = User(email=email, password_hash=hash_password(data.password), full_name=data.full_name)
        if role := await self.repo.get_role(DEFAULT_ROLE):
            user.roles.append(role)
        return await self.repo.add(user)

    async def login(self, email: str, password: str) -> TokenPair:
        user = await self.repo.get_by_email(email)
        if not user or not user.is_active or not verify_password(password, user.password_hash):
            raise AuthenticationError("Invalid email or password")
        return self._issue(user)

    async def refresh(self, refresh_token: str) -> TokenPair:
        try:
            payload = decode_token(refresh_token, "refresh")
        except jwt.PyJWTError as exc:
            raise AuthenticationError("Invalid refresh token") from exc
        user = await self.repo.get(uuid.UUID(payload["sub"]))
        if not user or not user.is_active:
            raise AuthenticationError("Invalid refresh token")
        return self._issue(user)

    @staticmethod
    def _issue(user: User) -> TokenPair:
        sub = str(user.id)
        return TokenPair(access_token=create_token(sub, "access"), refresh_token=create_token(sub, "refresh"))
