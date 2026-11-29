"""governance events: who changed a document's governance, when, and its state before and after; append-only

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-29 07:52:42.245385

Additive: one new table, no change to existing tables. The code deployed before P1.2 doesn't know the table and keeps
working. Triggers make Postgres refuse UPDATE, DELETE and TRUNCATE on it, so the history can only grow.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0005'
down_revision: Union[str, Sequence[str], None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create governance_events, and the triggers that keep it append-only."""
    op.create_table(
        "governance_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(100), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("filename", sa.String(200), nullable=False),
        # The document's governance as JSON text, as audit_log keeps its lists: {approved, retired, review_date}
        sa.Column("before", sa.Text(), nullable=False),
        sa.Column("after", sa.Text(), nullable=False),
    )
    # /governance-events?filename=… reads one document's history
    op.create_index("ix_governance_events_filename", "governance_events", ["filename"])
    # Append-only, enforced by Postgres itself: an UPDATE, DELETE or TRUNCATE of the table raises an error, which
    # undoes the statement. Only the table's owner could drop the triggers. The message is joined with ||, not
    # RAISE's % placeholder: the SQL passes through SQLAlchemy, which doubles every % for the database driver, and
    # `alembic upgrade --sql` would print a %% that RAISE reads differently.
    op.execute("""
        CREATE FUNCTION governance_events_refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION USING MESSAGE = 'governance_events is append-only: ' || TG_OP || ' refused';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER governance_events_no_update_or_delete
        BEFORE UPDATE OR DELETE ON governance_events
        FOR EACH ROW EXECUTE FUNCTION governance_events_refuse_change()
    """)
    # A separate trigger, because TRUNCATE empties the table without touching its rows one by one
    op.execute("""
        CREATE TRIGGER governance_events_no_truncate
        BEFORE TRUNCATE ON governance_events
        FOR EACH STATEMENT EXECUTE FUNCTION governance_events_refuse_change()
    """)


def downgrade() -> None:
    """Refused: dropping the table would delete the governance history, which is append-only by design."""
    raise NotImplementedError("additive migration: to roll back, redeploy the previous code, which ignores "
                              "this table; dropping it would delete the governance history")
