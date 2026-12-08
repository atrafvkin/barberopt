"""Store reviewed Excel employee header aliases in each DIKIDI source."""

import sqlalchemy as sa
from alembic import op

revision = "0006_dikidi_excel_aliases"
down_revision = "0005_dikidi_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dikidi_excel_employee_aliases",
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("employee_external_id", sa.String(160), nullable=False),
        sa.Column("kind", sa.String(12), server_default="employee", nullable=False),
        sa.Column("header", sa.String(160), nullable=False),
        sa.CheckConstraint("kind = 'employee'", name="ck_dikidi_excel_alias_kind"),
        sa.UniqueConstraint("source_id", "header", name="uq_dikidi_excel_alias_header"),
        sa.ForeignKeyConstraint(
            ("source_id", "kind", "employee_external_id"),
            (
                "external_identities.source_id",
                "external_identities.kind",
                "external_identities.external_id",
            ),
            name="fk_dikidi_excel_alias_employee",
        ),
        sa.PrimaryKeyConstraint("source_id", "employee_external_id"),
    )


def downgrade() -> None:
    op.drop_table("dikidi_excel_employee_aliases")
