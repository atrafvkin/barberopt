"""external source mappings, service references, and import history

Revision ID: 0002_integrations
Revises: 0001_core
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002_integrations"
down_revision = "0001_core"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "external_sources",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.String(length=80), nullable=False),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(("organization_id",), ("organizations.id",)),
        sa.UniqueConstraint(
            "organization_id", "key", name="uq_external_source_org_key"
        ),
    )
    op.create_table(
        "service_references",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("category", sa.String(length=40), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(("organization_id",), ("organizations.id",)),
    )
    op.create_table(
        "external_identities",
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=12), nullable=False),
        sa.Column("external_id", sa.String(length=160), nullable=False),
        sa.Column("internal_id", sa.Uuid(), nullable=False),
        sa.Column("payload_digest", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('branch', 'employee', 'service', 'shift')",
            name="ck_external_identity_kind",
        ),
        sa.PrimaryKeyConstraint("source_id", "kind", "external_id"),
        sa.ForeignKeyConstraint(("source_id",), ("external_sources.id",)),
        sa.UniqueConstraint(
            "source_id", "kind", "internal_id", name="uq_external_identity_local"
        ),
    )
    op.create_table(
        "import_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=7), nullable=False),
        sa.Column("error_code", sa.String(length=40), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created", sa.Integer(), nullable=False),
        sa.Column("linked", sa.Integer(), nullable=False),
        sa.Column("updated", sa.Integer(), nullable=False),
        sa.Column("unchanged", sa.Integer(), nullable=False),
        sa.Column("changes", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(
            "status IN ('success', 'empty', 'error')", name="ck_import_run_status"
        ),
        sa.CheckConstraint(
            "(status = 'error') = (error_code IS NOT NULL)", name="ck_import_run_error"
        ),
        sa.CheckConstraint("finished_at >= started_at", name="ck_import_run_time"),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(("source_id",), ("external_sources.id",)),
    )
    op.create_index(
        "ix_import_run_source_started", "import_runs", ("source_id", "started_at")
    )


def downgrade() -> None:
    op.drop_index("ix_import_run_source_started", table_name="import_runs")
    op.drop_table("import_runs")
    op.drop_table("external_identities")
    op.drop_table("service_references")
    op.drop_table("external_sources")
