from datetime import date, datetime, time
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Time,
    UniqueConstraint,
    false,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from barberopt.db import Base, Timestamped


class DikidiConnection(Timestamped, Base):
    __tablename__ = "dikidi_connections"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "branch_id"),
            ("branches.organization_id", "branches.id"),
            name="fk_dikidi_connection_branch",
        ),
        UniqueConstraint(
            "organization_id", "branch_id", name="uq_dikidi_connection_branch"
        ),
        UniqueConstraint(
            "organization_id", "project_id", name="uq_dikidi_connection_project"
        ),
        CheckConstraint(
            "project_id ~ '^[1-9][0-9]{0,19}$'", name="ck_dikidi_connection_project"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    branch_id: Mapped[UUID]
    project_id: Mapped[str] = mapped_column(String(20))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=true())
    authorization_required: Mapped[bool] = mapped_column(
        Boolean, server_default=false()
    )
    morning_time: Mapped[time] = mapped_column(Time, server_default="08:00:00")
    evening_time: Mapped[time | None] = mapped_column(Time)


class DikidiSyncJob(Timestamped, Base):
    __tablename__ = "dikidi_sync_jobs"
    __table_args__ = (
        CheckConstraint("mode IN ('morning', 'evening')", name="ck_dikidi_job_mode"),
        CheckConstraint(
            "status IN ('queued', 'running', 'success', 'empty', 'partial', "
            "'error', 'auth_required')",
            name="ck_dikidi_job_status",
        ),
        CheckConstraint(
            "end_date >= start_date AND end_date - start_date < 31",
            name="ck_dikidi_job_dates",
        ),
        CheckConstraint("attempts BETWEEN 0 AND 3", name="ck_dikidi_job_attempts"),
        CheckConstraint(
            "((status = 'running') = (lease_token IS NOT NULL)) AND "
            "((status = 'running') = (lease_until IS NOT NULL))",
            name="ck_dikidi_job_lease",
        ),
        CheckConstraint(
            "(status IN ('queued', 'running')) = (finished_at IS NULL)",
            name="ck_dikidi_job_finished",
        ),
        UniqueConstraint(
            "connection_id", "mode", "scheduled_date", name="uq_dikidi_job_scheduled"
        ),
        Index(
            "uq_dikidi_job_active",
            "connection_id",
            "mode",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
        Index("ix_dikidi_job_connection_created", "connection_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    connection_id: Mapped[UUID] = mapped_column(ForeignKey("dikidi_connections.id"))
    mode: Mapped[str] = mapped_column(String(8))
    start_date: Mapped[date]
    end_date: Mapped[date]
    scheduled_date: Mapped[date | None]
    status: Mapped[str] = mapped_column(String(14))
    attempts: Mapped[int] = mapped_column(server_default="0")
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    allow_auth_retry: Mapped[bool] = mapped_column(Boolean, server_default=false())
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[UUID | None]
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(40))
    import_run_id: Mapped[UUID | None]
    counts: Mapped[dict[str, int]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    events: Mapped[list[dict[str, str | int]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
