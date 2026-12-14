"""Assign Bazarify provider codes (BZ-V-0001)

Revision ID: a1b2c3d4e5f6
Revises: 1edc0b465d02
Create Date: 2026-12-14 11:38:00.000000

"""

from typing import Sequence, Union

from alembic import op

revision: str = "a1b2c3d4e5f6"
down_revision: Union[str, Sequence[str], None] = "1edc0b465d02"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Every provider gets a stable Bazarify code (BZ-V-0001…). Orio/external ids stay in credentials."""
    op.execute("CREATE SEQUENCE IF NOT EXISTS provider_code_seq")
    op.execute(
        """
        DO $$
        DECLARE
          r RECORD;
          n INT := 0;
        BEGIN
          FOR r IN SELECT id FROM providers ORDER BY created_at, id
          LOOP
            n := n + 1;
            UPDATE providers
               SET code = 'BZ-V-' || LPAD(n::text, 4, '0')
             WHERE id = r.id;
          END LOOP;
          IF n = 0 THEN
            PERFORM setval('provider_code_seq', 1, false);
          ELSE
            PERFORM setval('provider_code_seq', n, true);
          END IF;
        END $$;
        """
    )


def downgrade() -> None:
    """Codes are not restored to previous orio_* values; only drop the sequence."""
    op.execute("DROP SEQUENCE IF EXISTS provider_code_seq")
