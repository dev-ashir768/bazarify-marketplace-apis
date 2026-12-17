"""promotions: seasonal boosts for stores / categories / keywords

Revision ID: f7a8b9c0d1e2
Revises: e6f7a8b9c0d1
Create Date: 2026-12-17 10:00:00
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f7a8b9c0d1e2"
down_revision = "e6f7a8b9c0d1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    strength = postgresql.ENUM("light", "medium", "strong", name="promotion_strength", create_type=False)
    strength.create(op.get_bind(), checkfirst=True)
    op.create_table(
        "promotions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("strength", strength, nullable=False, server_default="medium"),
        sa.Column("stores", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("categories", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("keywords", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("starts_at", sa.DateTime(timezone=True)),
        sa.Column("ends_at", sa.DateTime(timezone=True)),
        sa.Column("show_on_home", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("home_title", sa.String(80)),
        sa.Column("home_limit", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


    op.execute("""
        INSERT INTO menus (id, parent_id, key, title, icon, path, permission_code, sort_order, is_active)
        SELECT gen_random_uuid(), m.id, 'ranking.promotions', 'Promotions', 'megaphone',
               '/ranking/promotions', 'catalog:read', 5, true
        FROM menus m WHERE m.key = 'ranking'
        ON CONFLICT (key) DO NOTHING
    """)


def downgrade() -> None:
    op.execute("DELETE FROM menus WHERE key = 'ranking.promotions'")
    op.drop_table("promotions")
    op.execute("DROP TYPE IF EXISTS promotion_strength")
