"""promotions: hand-picked products

Revision ID: b9c0d1e2f3a4
Revises: a8b9c0d1e2f3
Create Date: 2026-12-17 11:30:00
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b9c0d1e2f3a4"
down_revision = "a8b9c0d1e2f3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "promotions", sa.Column("products", postgresql.JSONB(), nullable=False, server_default="[]")
    )


def downgrade() -> None:
    op.drop_column("promotions", "products")
