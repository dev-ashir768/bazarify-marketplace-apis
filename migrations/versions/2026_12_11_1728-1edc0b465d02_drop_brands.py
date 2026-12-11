"""drop brands

Revision ID: 1edc0b465d02
Revises: 99b8707bb773
Create Date: 2026-12-11 17:28:18.796422

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '1edc0b465d02'
down_revision: Union[str, Sequence[str], None] = '99b8707bb773'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """A store is the label it sells, so the separate brand concept goes: products lose
    brand_id, the brands table and the portal's Brands menu are removed."""
    op.drop_index(op.f('ix_products_brand_id'), table_name='products')
    op.drop_constraint(op.f('fk_products_brand_id_brands'), 'products', type_='foreignkey')
    op.drop_column('products', 'brand_id')
    op.drop_table('brands')
    # Admin locks on the removed field.
    op.execute("UPDATE products SET locked_fields = locked_fields - 'brand_id' WHERE locked_fields ? 'brand_id'")
    op.execute("DELETE FROM menus WHERE key = 'catalog.brands'")


def downgrade() -> None:
    """Schema only: brand data and the menu entry are not restored."""
    op.create_table('brands',
    sa.Column('id', sa.UUID(), autoincrement=False, nullable=False),
    sa.Column('name', sa.VARCHAR(length=150), autoincrement=False, nullable=False),
    sa.Column('slug', sa.VARCHAR(length=160), autoincrement=False, nullable=False),
    sa.Column('created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), autoincrement=False, nullable=False),
    sa.Column('updated_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), autoincrement=False, nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_brands')),
    sa.UniqueConstraint('slug', name=op.f('uq_brands_slug'))
    )
    op.add_column('products', sa.Column('brand_id', sa.UUID(), autoincrement=False, nullable=True))
    op.create_foreign_key(op.f('fk_products_brand_id_brands'), 'products', 'brands', ['brand_id'], ['id'], ondelete='SET NULL')
    op.create_index(op.f('ix_products_brand_id'), 'products', ['brand_id'], unique=False)
