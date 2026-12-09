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

LATE_PROPOSAL_KOPECKS = 20_000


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


class WorkdayCheckinRequest(Base):
    __tablename__ = "workday_checkin_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "branch_id", "employee_id", "workday_id"),
            (
                "workdays.organization_id",
                "workdays.branch_id",
                "workdays.employee_id",
                "workdays.id",
            ),
            name="fk_workday_checkin_request_workday",
        ),
    )

    organization_id: Mapped[UUID] = mapped_column(primary_key=True)
    employee_id: Mapped[UUID] = mapped_column(primary_key=True)
    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    branch_id: Mapped[UUID]
    workday_id: Mapped[UUID]
    requested_work_shift_id: Mapped[UUID | None]


class WorkdayViolation(Base):
    __tablename__ = "workday_violations"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "workday_id", "kind", name="uq_workday_violation_kind"
        ),
        UniqueConstraint(
            "organization_id", "workday_id", "id", name="uq_workday_violation_scope_id"
        ),
        ForeignKeyConstraint(
            ("organization_id", "workday_id"),
            ("workdays.organization_id", "workdays.id"),
            name="fk_workday_violation_workday",
        ),
        ForeignKeyConstraint(
            ("organization_id", "confirmed_by_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_workday_violation_confirmer",
        ),
        ForeignKeyConstraint(
            ("organization_id", "cancelled_by_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_workday_violation_canceller",
        ),
        CheckConstraint(
            "(kind = 'late' AND basis = 'work_shift_snapshot' AND late_seconds IS NOT NULL AND late_seconds > 0) OR "
            "(kind = 'badge' AND basis = 'staff_review' AND late_seconds IS NULL AND confirmed_at IS NOT NULL)",
            name="ck_workday_violation_basis",
        ),
        CheckConstraint(
            "(confirmed_at IS NULL AND confirmed_by_account_id IS NULL AND confirmation_reason IS NULL) OR "
            "(confirmed_at IS NOT NULL AND confirmed_at >= observed_at "
            "AND confirmed_by_account_id IS NOT NULL AND NULLIF(btrim(confirmation_reason), '') IS NOT NULL)",
            name="ck_workday_violation_confirmation",
        ),
        CheckConstraint(
            "(cancelled_at IS NULL AND cancelled_by_account_id IS NULL AND cancellation_reason IS NULL) OR "
            "(cancelled_at IS NOT NULL AND cancelled_at >= COALESCE(confirmed_at, observed_at) "
            "AND cancelled_by_account_id IS NOT NULL AND NULLIF(btrim(cancellation_reason), '') IS NOT NULL)",
            name="ck_workday_violation_cancellation",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    workday_id: Mapped[UUID]
    kind: Mapped[str] = mapped_column(String(8))
    basis: Mapped[str] = mapped_column(String(24))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    late_seconds: Mapped[int | None]
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by_account_id: Mapped[UUID | None]
    confirmation_reason: Mapped[str | None] = mapped_column(String(500))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by_account_id: Mapped[UUID | None]
    cancellation_reason: Mapped[str | None] = mapped_column(String(500))

    @property
    def status(self) -> str:
        if self.cancelled_at is not None:
            return "cancelled"
        return "confirmed" if self.confirmed_at is not None else "pending"


class WorkdayCorrection(Base):
    __tablename__ = "workday_corrections"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "workday_id", name="uq_workday_correction_proposal"
        ),
        ForeignKeyConstraint(
            ("organization_id", "workday_id", "violation_id"),
            (
                "workday_violations.organization_id",
                "workday_violations.workday_id",
                "workday_violations.id",
            ),
            name="fk_workday_correction_violation",
        ),
        ForeignKeyConstraint(
            ("organization_id", "proposed_by_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_workday_correction_proposer",
        ),
        ForeignKeyConstraint(
            ("organization_id", "cancelled_by_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_workday_correction_canceller",
        ),
        CheckConstraint(
            f"amount_kopecks = {LATE_PROPOSAL_KOPECKS}",
            name="ck_workday_correction_amount",
        ),
        CheckConstraint(
            "(cancelled_at IS NULL AND cancelled_by_account_id IS NULL AND cancellation_reason IS NULL) OR "
            "(cancelled_at IS NOT NULL AND cancelled_at >= proposed_at "
            "AND cancelled_by_account_id IS NOT NULL AND NULLIF(btrim(cancellation_reason), '') IS NOT NULL)",
            name="ck_workday_correction_cancellation",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    workday_id: Mapped[UUID]
    violation_id: Mapped[UUID]
    amount_kopecks: Mapped[int]
    proposed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    proposed_by_account_id: Mapped[UUID]
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by_account_id: Mapped[UUID | None]
    cancellation_reason: Mapped[str | None] = mapped_column(String(500))

    @property
    def status(self) -> str:
        return "cancelled" if self.cancelled_at is not None else "proposed"
