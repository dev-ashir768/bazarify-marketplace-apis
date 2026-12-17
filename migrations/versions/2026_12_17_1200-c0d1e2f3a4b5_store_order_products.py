"""store order: featured products per store

Revision ID: c0d1e2f3a4b5
Revises: b9c0d1e2f3a4
Create Date: 2026-12-17 12:00:00
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c0d1e2f3a4b5"
down_revision = "b9c0d1e2f3a4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "store_order", sa.Column("product_ids", postgresql.JSONB(), nullable=False, server_default="[]")
    )


def downgrade() -> None:
    op.drop_column("store_order", "product_ids")
