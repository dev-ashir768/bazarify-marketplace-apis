"""Management commands.

uv run python -m app.cli create-super-admin owner@example.com
echo "$PASSWORD" | docker compose exec -T api \\
    python -m app.cli create-super-admin owner@example.com --password-stdin

(`create-admin` is kept as an alias. Other roles - admin, pm, ... - are created in the portal.)
"""

import argparse
import asyncio
import getpass
import sys

from pydantic import EmailStr, TypeAdapter, ValidationError

import app.models  # noqa: F401 - load every model so FKs across modules resolve
from app.core.db import worker_sessionmaker
from app.core.security import hash_password
from app.modules.users.models import SUPER_ADMIN, User
from app.modules.users.repository import UserRepository


async def create_super_admin(email: str, password: str) -> None:
    sm, engine = worker_sessionmaker()
    try:
        async with sm() as s:
            repo = UserRepository(s)
            role = await repo.get_role(SUPER_ADMIN)
            if role is None:
                sys.exit(f"Role '{SUPER_ADMIN}' missing; run migrations first.")
            user = await repo.get_by_email(email)
            if user is None:
                # Set roles at construction: touching the relationship of an unsaved object would
                # trigger a lazy load, which async SQLAlchemy can't do.
                customer = await repo.get_role("customer")
                roles = [role, customer] if customer else [role]
                user = User(email=email.lower(), password_hash=hash_password(password), roles=roles)
                s.add(user)
            elif role not in user.roles:  # existing user (roles eager-loaded): promote, password unchanged
                user.roles.append(role)
            await s.commit()
            print(f"Super admin ready: {user.email}")
    finally:
        await engine.dispose()


create_admin = create_super_admin  # backwards-compatible name


def main() -> None:
    parser = argparse.ArgumentParser(prog="app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser(
        "create-super-admin", aliases=["create-admin"], help="create a user (or promote one) to super admin"
    )
    p.add_argument("email")
    p.add_argument("--password-stdin", action="store_true", help="read the password from stdin (scripts)")
    args = parser.parse_args()

    if args.cmd in ("create-super-admin", "create-admin"):
        try:  # same rules as login, so the account can actually sign in
            args.email = TypeAdapter(EmailStr).validate_python(args.email)
        except ValidationError:
            sys.exit(f"Invalid email address: {args.email}")
        password = sys.stdin.readline().rstrip("\n") if args.password_stdin else getpass.getpass("Password: ")
        if len(password) < 8:
            sys.exit("Password too short")
        asyncio.run(create_super_admin(args.email, password))


if __name__ == "__main__":
    main()
