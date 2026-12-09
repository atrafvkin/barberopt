"""Factual workdays and attendance evidence, separate from the imported schedule."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from barberopt.db import Base, Timestamped


class Workday(Timestamped, Base):
    __tablename__ = "workdays"
    __table_args__ = (
        UniqueConstraint("organization_id", "id", name="uq_workday_org_id"),
        UniqueConstraint(
            "organization_id",
            "branch_id",
            "employee_id",
            "id",
            name="uq_workday_scope_id",
        ),
        UniqueConstraint("work_shift_id", name="uq_workday_planned_shift"),
        ForeignKeyConstraint(
            ("organization_id", "branch_id"),
            ("branches.organization_id", "branches.id"),
            name="fk_workday_branch",
        ),
        ForeignKeyConstraint(
            ("organization_id", "employee_id"),
            ("employees.organization_id", "employees.id"),
            name="fk_workday_employee",
        ),
        ForeignKeyConstraint(
            ("organization_id", "checked_in_by_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_workday_checkin_actor",
        ),
        ForeignKeyConstraint(
            ("organization_id", "plan_resolved_by_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_workday_plan_actor",
        ),
        ForeignKeyConstraint(
            ("organization_id", "branch_id", "chair_id"),
            (
                "inventory_locations.organization_id",
                "inventory_locations.branch_id",
                "inventory_locations.id",
            ),
            name="fk_workday_chair",
        ),
        CheckConstraint(
            "(work_shift_id IS NULL AND planned_starts_at IS NULL AND planned_ends_at IS NULL) OR "
            "(work_shift_id IS NOT NULL AND planned_starts_at IS NOT NULL "
            "AND planned_ends_at IS NOT NULL AND planned_ends_at > planned_starts_at)",
            name="ck_workday_plan_snapshot",
        ),
        CheckConstraint(
            "(plan_resolved_at IS NULL AND plan_resolved_by_account_id IS NULL "
            "AND plan_resolution_reason IS NULL) OR "
            "(plan_resolved_at IS NOT NULL AND plan_resolved_at >= checked_in_at "
            "AND plan_resolved_by_account_id IS NOT NULL AND work_shift_id IS NOT NULL "
            "AND NULLIF(btrim(plan_resolution_reason), '') IS NOT NULL)",
            name="ck_workday_plan_resolution",
        ),
        CheckConstraint(
            "(ended_at IS NULL OR ended_at >= checked_in_at) AND "
            "(badge_confirmed_at IS NULL OR (badge_confirmed_at >= checked_in_at "
            "AND (ended_at IS NULL OR badge_confirmed_at <= ended_at)))",
            name="ck_workday_event_order",
        ),
        Index(
            "uq_workday_active_employee",
            "organization_id",
            "employee_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
        Index(
            "ix_workday_branch_checked_in",
            "organization_id",
            "branch_id",
            "checked_in_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    branch_id: Mapped[UUID]
    employee_id: Mapped[UUID]
    checked_in_by_account_id: Mapped[UUID]
    checked_in_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    timezone: Mapped[str] = mapped_column(String(64), server_default="Europe/Moscow")
    work_shift_id: Mapped[UUID | None] = mapped_column(ForeignKey("work_shifts.id"))
    planned_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    planned_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    plan_resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    plan_resolved_by_account_id: Mapped[UUID | None]
    plan_resolution_reason: Mapped[str | None] = mapped_column(String(500))
    chair_id: Mapped[UUID | None]
    badge_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
