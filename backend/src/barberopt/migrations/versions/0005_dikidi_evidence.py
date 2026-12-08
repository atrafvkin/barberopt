"""retain DIKIDI evidence and separate attendance from fulfillment

Revision ID: 0005_dikidi_evidence
Revises: 0004_dikidi_control
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0005_dikidi_evidence"
down_revision = "0004_dikidi_control"
branch_labels = None
depends_on = None

old_statuses = "status IN ('planned', 'completed', 'no_show', 'cancelled', 'unknown')"
new_statuses = (
    "status IN ('planned', 'confirmed', 'arrived', 'completed', "
    "'no_show', 'cancelled', 'removed', 'unknown')"
)


def upgrade() -> None:
    for table in ("dikidi_runs", "dikidi_visits"):
        op.add_column(
            table, sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()))
        )
    op.drop_constraint("ck_dikidi_visit_status", "dikidi_visits", type_="check")
    op.create_check_constraint("ck_dikidi_visit_status", "dikidi_visits", new_statuses)


def downgrade() -> None:
    op.drop_constraint("ck_dikidi_visit_status", "dikidi_visits", type_="check")
    op.execute(
        "UPDATE dikidi_visits SET status = CASE status "
        "WHEN 'confirmed' THEN 'planned' "
        "WHEN 'arrived' THEN 'completed' "
        "WHEN 'removed' THEN 'cancelled' END "
        "WHERE status IN ('confirmed', 'arrived', 'removed')"
    )
    op.create_check_constraint("ck_dikidi_visit_status", "dikidi_visits", old_statuses)
    for table in ("dikidi_visits", "dikidi_runs"):
        op.drop_column(table, "evidence")
