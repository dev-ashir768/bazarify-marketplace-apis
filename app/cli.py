"""Management commands.

uv run python -m app.cli create-admin admin@example.com
"""

import argparse
import asyncio
import getpass
import sys

import app.models  # noqa: F401 - load every model so FKs across modules resolve
from app.core.db import worker_sessionmaker
from app.core.security import hash_password
from app.modules.users.models import User
from app.modules.users.repository import UserRepository


async def create_admin(email: str, password: str) -> None:
    sm, engine = worker_sessionmaker()
    try:
        async with sm() as s:
            repo = UserRepository(s)
            role = await repo.get_role("admin")
            if role is None:
                sys.exit("Role 'admin' missing; run migrations first.")
            user = await repo.get_by_email(email)
            if user is None:
                user = await repo.add(User(email=email.lower(), password_hash=hash_password(password)))
            if role not in user.roles:
                user.roles.append(role)
            await s.commit()
            print(f"Admin ready: {user.email}")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create-admin", help="create a user (or promote an existing one) to admin")
    p.add_argument("email")
    args = parser.parse_args()

    if args.cmd == "create-admin":
        password = getpass.getpass("Password (min 8 chars): ")
        if len(password) < 8:
            sys.exit("Password too short")
        asyncio.run(create_admin(args.email, password))


if __name__ == "__main__":
    main()
