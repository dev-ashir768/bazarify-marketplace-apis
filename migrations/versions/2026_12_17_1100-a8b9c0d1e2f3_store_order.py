"""store order: admin-chosen order of leading stores

Revision ID: a8b9c0d1e2f3
Revises: f7a8b9c0d1e2
Create Date: 2026-12-17 11:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "a8b9c0d1e2f3"
down_revision = "f7a8b9c0d1e2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "store_order",
        sa.Column("slug", sa.String(220), primary_key=True),
        sa.Column("position", sa.Integer(), nullable=False),
    )
    op.create_index("ix_store_order_position", "store_order", ["position"])
    op.execute("""
        INSERT INTO menus (id, parent_id, key, title, icon, path, permission_code, sort_order, is_active)
        SELECT gen_random_uuid(), m.id, 'ranking.store_order', 'Store order', 'list-ordered',
               '/ranking/store-order', 'catalog:read', 6, true
        FROM menus m WHERE m.key = 'ranking'
        ON CONFLICT (key) DO NOTHING
    """)


def downgrade() -> None:
    op.execute("DELETE FROM menus WHERE key = 'ranking.store_order'")
    op.drop_index("ix_store_order_position", table_name="store_order")
    op.drop_table("store_order")
