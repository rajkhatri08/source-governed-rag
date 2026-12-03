"""audit conflicts: each audit row records where the answer's sources disagree

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-03 10:00:00.000000

Additive: one nullable column, no default, no change to existing rows. The code deployed before P2.4 doesn't know
the column and keeps working, so the database can be migrated before the new code is deployed. The new code writes
it on every question and reads it in /audit, so it must not be deployed first.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0008'
down_revision: Union[str, Sequence[str], None] = '0007'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add conflicts to audit_log."""
    # JSON list of govern.compare_obligations' reports; null for rows written before P2.4
    op.add_column("audit_log", sa.Column("conflicts", sa.Text()))


def downgrade() -> None:
    """Refused: it would delete recorded conflicts from an append-only log, and no rollback needs it."""
    raise NotImplementedError("additive migration: to roll back, redeploy the previous code, which ignores "
                              "this column; dropping it would delete recorded conflicts")
