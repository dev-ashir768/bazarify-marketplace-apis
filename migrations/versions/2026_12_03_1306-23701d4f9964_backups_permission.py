"""backups permission

Revision ID: 23701d4f9964
Revises: 078a69fd3872
Create Date: 2026-12-03 13:06:06.478359

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '23701d4f9964'
down_revision: Union[str, Sequence[str], None] = '078a69fd3872'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    import uuid

    import sqlalchemy as sa

    perms = sa.table("permissions", sa.column("id", sa.Uuid), sa.column("code", sa.String),
                     sa.column("description", sa.String))
    op.bulk_insert(perms, [{
        "id": uuid.uuid4(), "code": "backups:manage",
        "description": "List backups, request one, create one-time download links (full data export)",
    }])


def downgrade() -> None:
    op.execute("DELETE FROM permissions WHERE code = 'backups:manage'")
