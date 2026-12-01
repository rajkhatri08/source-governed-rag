"""obligations: the time limits the extraction found in each document, verified by code; each document's extraction status

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-01 10:00:00.000000

Additive: one new table, and two nullable columns on documents. The code deployed before P2.2 knows neither and keeps
working; a document it inserts has no extraction status, which extract_all.py picks up.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0007'
down_revision: Union[str, Sequence[str], None] = '0006'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create obligations, and add documents.extraction_status and documents.extractor_version."""
    op.create_table(
        "obligations",
        sa.Column("id", sa.Integer(), primary_key=True),
        # Deleting a document (only the clean-up after a failed upload does) deletes its obligations with it
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("documents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("chunk_id", sa.String(255), nullable=False),
        sa.Column("chunk_hash", sa.String(64), nullable=False),
        # No check constraint: the topics belong to an extractor version, and an older version's rows must stay valid
        sa.Column("topic", sa.String(30), nullable=False),
        sa.Column("obligation", sa.Text(), nullable=False),
        sa.Column("recipient", sa.Text()),
        sa.Column("value", sa.Integer()),
        sa.Column("unit", sa.Text()),
        # The time limit in hours; null when its unit can't be compared (working days) or it has no number
        sa.Column("hours", sa.Integer()),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("extractor_version", sa.String(50), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    # GET /documents/{filename}/obligations reads one document's rows; from P2.4, each question reads its chunks' rows
    op.create_index("ix_obligations_document_id", "obligations", ["document_id"])
    op.create_index("ix_obligations_chunk_id", "obligations", ["chunk_id"])
    # Nullable, so every existing row, and every row the code deployed before P2.2 inserts, is "never extracted"
    op.add_column("documents", sa.Column("extraction_status", sa.String(10)))
    op.add_column("documents", sa.Column("extractor_version", sa.String(50)))
    # A null passes a check constraint, so it only refuses a status other than these two
    op.create_check_constraint("ck_documents_extraction_status", "documents",
                               "extraction_status IN ('done', 'failed')")


def downgrade() -> None:
    """Refused: dropping the table would delete every extracted obligation."""
    raise NotImplementedError("additive migration: to roll back, redeploy the previous code, which ignores "
                              "this table and these columns; dropping them would delete every extracted obligation")
