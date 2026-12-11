"""Bootstrap local/dev DB: super admin + portal menus. No mock vendors/stores/orders.

    make seed

Reads SEED_ADMIN_EMAIL / SEED_ADMIN_PASSWORD from `.env` (via app settings).
Menus are inserted only when missing (by key). Never run against production.
"""

from __future__ import annotations

import asyncio
import uuid

from sqlalchemy import select

import app.models  # noqa: F401
from app.cli import create_super_admin
from app.core.config import get_settings
from app.core.db import worker_sessionmaker
from app.modules.menus.models import Menu

# (key, title, icon, path, permission, children) — keep in sync with menu migrations
MENUS: list[tuple] = [
    ("dashboard", "Dashboard", "layout-dashboard", "/dashboard", "analytics:read", []),
    (
        "catalog",
        "Catalog",
        "package",
        None,
        None,
        [
            ("catalog.products", "Products", "box", "/catalog/products", "catalog:read", []),
            ("catalog.categories", "Categories", "folder-tree", "/catalog/categories", "catalog:read", []),
            ("catalog.brands", "Brands", "tag", "/catalog/brands", "catalog:read", []),
            ("catalog.stores", "Stores", "store", "/catalog/stores", "catalog:read", []),
            ("catalog.matches", "Match review", "git-merge", "/catalog/matches", "catalog:manage", []),
            ("catalog.images", "Images", "image", "/catalog/images", "images:read", []),
            ("catalog.banners", "Home banners", "images", "/catalog/banners", "catalog:read", []),
        ],
    ),
    ("orders", "Orders", "shopping-cart", "/orders", "orders:read", []),
    (
        "providers",
        "Providers",
        "plug",
        None,
        None,
        [
            ("providers.list", "Providers", "plug", "/providers", "providers:read", []),
            ("providers.sync", "Sync jobs", "refresh-cw", "/providers/sync-jobs", "providers:read", []),
        ],
    ),
    ("reviews", "Reviews", "star", "/reviews", "reviews:read", []),
    (
        "ranking",
        "Ranking",
        "trending-up",
        None,
        None,
        [
            ("ranking.rules", "Ranking rules", "sliders", "/ranking/rules", "catalog:read", []),
            ("ranking.ml", "Learned ranking", "brain", "/ranking/ml", "catalog:read", []),
            (
                "ranking.recommendations",
                "Recommendations",
                "sparkles",
                "/ranking/recommendations",
                "catalog:read",
                [],
            ),
        ],
    ),
    ("analytics", "Analytics", "bar-chart", "/analytics", "analytics:read", []),
    (
        "access",
        "Users & access",
        "shield",
        None,
        None,
        [
            ("access.users", "Users", "users", "/access/users", "users:manage", []),
            ("access.roles", "Roles & permissions", "key", "/access/roles", "roles:manage", []),
            ("access.menus", "Menus", "menu", "/access/menus", "menus:manage", []),
            ("access.audit", "Audit log", "scroll-text", "/access/audit", "audit:read", []),
        ],
    ),
    (
        "system",
        "System",
        "settings",
        None,
        None,
        [
            ("system.image_settings", "Image settings", "image", "/system/images", "images:manage", []),
            ("system.backups", "Backups", "database", "/system/backups", "backups:manage", []),
            ("system.health", "Health", "activity", "/system/health", "users:manage", []),
        ],
    ),
]


async def seed_menus() -> int:
    """Insert any menu keys that are missing. Does not overwrite admin edits."""
    sm, engine = worker_sessionmaker()
    added = 0
    try:
        async with sm() as s:
            existing = {m.key: m for m in await s.scalars(select(Menu))}

            async def ensure(
                items: list[tuple], parent_id: uuid.UUID | None
            ) -> None:
                nonlocal added
                for i, (key, title, icon, path, perm, children) in enumerate(items):
                    menu = existing.get(key)
                    if menu is None:
                        menu = Menu(
                            id=uuid.uuid4(),
                            parent_id=parent_id,
                            key=key,
                            title=title,
                            icon=icon,
                            path=path,
                            permission_code=perm,
                            sort_order=(i + 1) * 10,
                            is_active=True,
                        )
                        s.add(menu)
                        await s.flush()
                        existing[key] = menu
                        added += 1
                        print(f"menu: +{key}")
                    await ensure(children, menu.id)

            await ensure(MENUS, None)
            await s.commit()
    finally:
        await engine.dispose()
    return added


async def main() -> None:
    settings = get_settings()
    if settings.is_production:
        raise SystemExit("Refusing to seed in production")

    email = settings.seed_admin_email
    password = settings.seed_admin_password.get_secret_value() if settings.seed_admin_password else None
    if not email or not password:
        raise SystemExit("Set SEED_ADMIN_EMAIL and SEED_ADMIN_PASSWORD in .env")
    if len(password) < 8:
        raise SystemExit("SEED_ADMIN_PASSWORD must be at least 8 characters")

    await create_super_admin(email, password)
    n = await seed_menus()
    print(f"menus: {n} added (existing keys left alone)")


if __name__ == "__main__":
    asyncio.run(main())
