"""documents injection flags: what the upload scanner found in each document's text

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-04 18:00:00.000000

Additive: one nullable column, no default, no change to existing rows. Null means never scanned, as every row is
until scan_injection.py fills it; "[]" means scanned, nothing found. The code deployed before P3.1 doesn't know the
column and keeps working, so the database can be migrated before the new code is deployed. The new code can't start
without it: startup's read of the documents names every column, so it must not be deployed first.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0009'
down_revision: Union[str, Sequence[str], None] = '0008'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add injection_flags to documents."""
    # JSON list of injection.injection_flags' names, in its PATTERNS' order; null for rows never scanned
    op.add_column("documents", sa.Column("injection_flags", sa.Text()))


def downgrade() -> None:
    """Refused: no rollback needs it, and it would delete what the scanner found."""
    raise NotImplementedError("additive migration: to roll back, redeploy the previous code, which ignores "
                              "this column; dropping it would delete the scanner's flags")
