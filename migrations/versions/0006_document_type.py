"""document type: each document is a regulation or an internal policy

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-30 10:00:00.000000

Additive: one new column with a server default, so every existing row, and every row the code deployed before P2.1
inserts, is an internal policy; a check constraint allows only the two types. The data step makes the GDPR seed
documents regulations, and records that change in governance_events, as a reviewer's change is recorded.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0006'
down_revision: Union[str, Sequence[str], None] = '0005'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The seed documents that are regulations. On a database without them, the data step changes nothing.
REGULATIONS = "('gdpr_ch3.txt', 'gdpr1.pdf')"


def upgrade() -> None:
    """Add documents.doc_type, and make the GDPR seed documents regulations."""
    # NOT NULL with a server default: Postgres fills the default in for every existing row and for every INSERT that
    # leaves the column out, as the code deployed before P2.1 does, and from Postgres 11 without rewriting the table.
    # internal_policy is the safe default: an internal policy never sets the floor that others are compared with.
    op.add_column("documents", sa.Column("doc_type", sa.String(20), nullable=False, server_default="internal_policy"))
    op.create_check_constraint("ck_documents_doc_type", "documents", "doc_type IN ('regulation', 'internal_policy')")
    # The change is recorded first, while the rows still say internal_policy, then made: both in this migration's one
    # transaction. governance_events' triggers refuse only UPDATE, DELETE and TRUNCATE, so the INSERT is allowed.
    op.execute(f"""
        INSERT INTO governance_events (created_at, actor, action, filename, before, after)
        SELECT now(), 'migration 0006', 'set_doc_type', filename,
               json_build_object('approved', approved, 'retired', retired, 'review_date', review_date,
                                 'doc_type', 'internal_policy')::text,
               json_build_object('approved', approved, 'retired', retired, 'review_date', review_date,
                                 'doc_type', 'regulation')::text
        FROM documents
        WHERE filename IN {REGULATIONS} AND doc_type = 'internal_policy'
    """)
    op.execute(f"UPDATE documents SET doc_type = 'regulation' WHERE filename IN {REGULATIONS}")


def downgrade() -> None:
    """Refused: dropping the column would lose every document's type."""
    raise NotImplementedError("additive migration: to roll back, redeploy the previous code, which ignores "
                              "this column; dropping it would lose every document's type")
