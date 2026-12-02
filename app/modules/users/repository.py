import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.users.models import Role, User


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, user_id: uuid.UUID) -> User | None:
        return await self.session.get(User, user_id)

    async def get_by_email(self, email: str) -> User | None:
        return await self.session.scalar(select(User).where(User.email == email.lower()))

    async def get_role(self, name: str) -> Role | None:
        return await self.session.scalar(select(Role).where(Role.name == name))

    async def add(self, user: User) -> User:
        self.session.add(user)
        await self.session.flush()
        return user
