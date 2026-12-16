"""customers admin: permissions and menu entry

Revision ID: e6f7a8b9c0d1
Revises: d5e6f7a8b9c0
Create Date: 2026-12-16 14:00:00
"""

import uuid

import sqlalchemy as sa
from alembic import op

revision = "e6f7a8b9c0d1"
down_revision = "d5e6f7a8b9c0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    perms = sa.table(
        "permissions",
        sa.column("id", sa.Uuid),
        sa.column("code", sa.String),
        sa.column("description", sa.String),
    )
    op.bulk_insert(
        perms,
        [
            {
                "id": uuid.uuid4(),
                "code": "customers:read",
                "description": "View customer accounts, orders and sessions",
            },
            {
                "id": uuid.uuid4(),
                "code": "customers:manage",
                "description": "Disable customer accounts and sign them out",
            },
        ],
    )
    # Right after Orders (sort_order 30 in the seed) and before Providers.
    op.execute(
        """
        INSERT INTO menus (id, parent_id, key, title, icon, path, permission_code, sort_order, is_active)
        VALUES (gen_random_uuid(), NULL, 'customers', 'Customers', 'users-round', '/customers',
                'customers:read', 35, true)
        ON CONFLICT (key) DO NOTHING
        """
    )


def downgrade() -> None:
    op.execute("DELETE FROM menus WHERE key = 'customers'")
    op.execute("DELETE FROM permissions WHERE code LIKE 'customers:%'")
