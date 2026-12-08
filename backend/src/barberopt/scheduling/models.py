from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKeyConstraint, Index
from sqlalchemy.orm import Mapped, mapped_column

from barberopt.db import Base, Timestamped


class WorkShift(Timestamped, Base):
    __tablename__ = "work_shifts"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "employee_id", "branch_id"),
            (
                "employee_branches.organization_id",
                "employee_branches.employee_id",
                "employee_branches.branch_id",
            ),
            name="fk_shift_employee_branch",
        ),
        CheckConstraint("starts_at < ends_at", name="ck_shift_positive_duration"),
        Index("ix_shift_org_branch_start", "organization_id", "branch_id", "starts_at"),
        Index(
            "ix_shift_org_employee_start",
            "organization_id",
            "employee_id",
            "starts_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    employee_id: Mapped[UUID]
    branch_id: Mapped[UUID]
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
