"""branch DIKIDI connections and a durable synchronization queue

Revision ID: 0004_dikidi_control
Revises: 0003_dikidi_data
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004_dikidi_control"
down_revision = "0003_dikidi_data"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dikidi_connections",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("branch_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.String(length=20), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column(
            "authorization_required",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("morning_time", sa.Time(), server_default="08:00:00", nullable=False),
        sa.Column("evening_time", sa.Time(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ("organization_id", "branch_id"),
            ("branches.organization_id", "branches.id"),
            name="fk_dikidi_connection_branch",
        ),
        sa.UniqueConstraint(
            "organization_id", "branch_id", name="uq_dikidi_connection_branch"
        ),
        sa.UniqueConstraint(
            "organization_id", "project_id", name="uq_dikidi_connection_project"
        ),
        sa.CheckConstraint(
            "project_id ~ '^[1-9][0-9]{0,19}$'", name="ck_dikidi_connection_project"
        ),
    )
    op.create_table(
        "dikidi_sync_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("connection_id", sa.Uuid(), nullable=False),
        sa.Column("mode", sa.String(length=8), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("scheduled_date", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=14), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "allow_auth_retry", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_token", sa.Uuid(), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(length=40), nullable=True),
        sa.Column("import_run_id", sa.Uuid(), nullable=True),
        sa.Column(
            "counts",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "events",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(("connection_id",), ("dikidi_connections.id",)),
        sa.CheckConstraint("mode IN ('morning', 'evening')", name="ck_dikidi_job_mode"),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'success', 'empty', 'partial', "
            "'error', 'auth_required')",
            name="ck_dikidi_job_status",
        ),
        sa.CheckConstraint(
            "end_date >= start_date AND end_date - start_date < 31",
            name="ck_dikidi_job_dates",
        ),
        sa.CheckConstraint("attempts BETWEEN 0 AND 3", name="ck_dikidi_job_attempts"),
        sa.CheckConstraint(
            "((status = 'running') = (lease_token IS NOT NULL)) AND "
            "((status = 'running') = (lease_until IS NOT NULL))",
            name="ck_dikidi_job_lease",
        ),
        sa.CheckConstraint(
            "(status IN ('queued', 'running')) = (finished_at IS NULL)",
            name="ck_dikidi_job_finished",
        ),
        sa.UniqueConstraint(
            "connection_id", "mode", "scheduled_date", name="uq_dikidi_job_scheduled"
        ),
    )
    op.create_index(
        "uq_dikidi_job_active",
        "dikidi_sync_jobs",
        ("connection_id", "mode"),
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_index(
        "ix_dikidi_job_connection_created",
        "dikidi_sync_jobs",
        ("connection_id", "created_at"),
    )


def downgrade() -> None:
    op.drop_table("dikidi_sync_jobs")
    op.drop_table("dikidi_connections")
