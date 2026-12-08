from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from barberopt.db import Base, Timestamped


class Role(StrEnum):
    OWNER = "owner"
    ADMIN = "admin"
    MASTER = "master"


class Account(Timestamped, Base):
    __tablename__ = "accounts"
    __table_args__ = (
        UniqueConstraint("organization_id", "id", name="uq_account_org_id"),
        UniqueConstraint("organization_id", "employee_id", name="uq_account_employee"),
        ForeignKeyConstraint(
            ("organization_id", "employee_id"),
            ("employees.organization_id", "employees.id"),
            name="fk_account_employee",
        ),
        CheckConstraint("role IN ('owner', 'admin', 'master')", name="ck_account_role"),
        CheckConstraint(
            "(role = 'master') = (employee_id IS NOT NULL)",
            name="ck_account_master_employee",
        ),
        CheckConstraint("email = lower(email)", name="ck_account_email_lower"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id"))
    employee_id: Mapped[UUID | None]
    email: Mapped[str] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AccountBranch(Base):
    __tablename__ = "account_branches"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_account_branch_account",
        ),
        ForeignKeyConstraint(
            ("organization_id", "branch_id"),
            ("branches.organization_id", "branches.id"),
            name="fk_account_branch_branch",
        ),
    )

    organization_id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID] = mapped_column(primary_key=True)
    branch_id: Mapped[UUID] = mapped_column(primary_key=True)


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_session_account",
        ),
        Index("ix_auth_session_account", "organization_id", "account_id"),
    )

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    organization_id: Mapped[UUID]
    account_id: Mapped[UUID]
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AccountEvent(Base):
    __tablename__ = "account_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "actor_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_account_event_actor",
        ),
        ForeignKeyConstraint(
            ("organization_id", "target_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_account_event_target",
        ),
        CheckConstraint(
            "action IN ('created', 'disabled')", name="ck_account_event_action"
        ),
        Index("ix_account_event_target", "organization_id", "target_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    actor_id: Mapped[UUID]
    target_id: Mapped[UUID]
    action: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
