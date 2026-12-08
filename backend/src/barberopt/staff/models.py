from uuid import UUID, uuid4

from sqlalchemy import ForeignKey, ForeignKeyConstraint, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from barberopt.db import Base, Timestamped


class Employee(Timestamped, Base):
    __tablename__ = "employees"
    __table_args__ = (
        UniqueConstraint("organization_id", "id", name="uq_employee_org_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id"))
    name: Mapped[str] = mapped_column(String(160))


class EmployeeBranch(Timestamped, Base):
    __tablename__ = "employee_branches"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "employee_id"),
            ("employees.organization_id", "employees.id"),
            name="fk_employee_branch_employee",
        ),
        ForeignKeyConstraint(
            ("organization_id", "branch_id"),
            ("branches.organization_id", "branches.id"),
            name="fk_employee_branch_branch",
        ),
    )

    organization_id: Mapped[UUID] = mapped_column(primary_key=True)
    employee_id: Mapped[UUID] = mapped_column(primary_key=True)
    branch_id: Mapped[UUID] = mapped_column(primary_key=True)
