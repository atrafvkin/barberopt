"""Append-only working-day reports and organization compensation rules."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from barberopt.db import Base


class WorkdayReportRule(Base):
    __tablename__ = "workday_report_rules"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "published_by_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_workday_report_rule_publisher",
        ),
        CheckConstraint(
            "version > 0 AND (version = 1) = (published_by_account_id IS NULL)",
            name="ck_workday_report_rule_version",
        ),
        CheckConstraint(
            "haircut_rate_bps BETWEEN 0 AND 10000 AND sale_rate_bps BETWEEN 0 AND 10000",
            name="ck_workday_report_rule_rates",
        ),
    )

    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id"), primary_key=True
    )
    version: Mapped[int] = mapped_column(primary_key=True)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    published_by_account_id: Mapped[UUID | None]
    haircut_rate_bps: Mapped[int]
    sale_rate_bps: Mapped[int]


class WorkdayReportVersion(Base):
    __tablename__ = "workday_report_versions"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "workday_id", "version", name="uq_workday_report_version"
        ),
        UniqueConstraint(
            "organization_id",
            "workday_id",
            "submission_key",
            name="uq_workday_report_submission",
        ),
        ForeignKeyConstraint(
            ("organization_id", "workday_id"),
            ("workdays.organization_id", "workdays.id"),
            name="fk_workday_report_workday",
        ),
        ForeignKeyConstraint(
            ("organization_id", "actor_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_workday_report_actor",
        ),
        ForeignKeyConstraint(
            ("organization_id", "rule_version"),
            ("workday_report_rules.organization_id", "workday_report_rules.version"),
            name="fk_workday_report_rule",
        ),
        CheckConstraint(
            "(version = 1 AND revision_reason IS NULL) OR "
            "(version > 1 AND nullif(btrim(revision_reason), '') IS NOT NULL)",
            name="ck_workday_report_version_reason",
        ),
        CheckConstraint(
            "state IN ('complete', 'review_required')",
            name="ck_workday_report_state",
        ),
        CheckConstraint(
            "submission_key ~ '^[A-Za-z0-9._:-]{1,128}$' AND request_digest ~ '^[a-f0-9]{64}$'",
            name="ck_workday_report_request",
        ),
        CheckConstraint(
            "jsonb_typeof(source_snapshot) = 'object' "
            "AND jsonb_typeof(confirmation) = 'object' "
            "AND jsonb_typeof(snapshot) = 'object'",
            name="ck_workday_report_snapshot",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    workday_id: Mapped[UUID]
    version: Mapped[int]
    actor_account_id: Mapped[UUID]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    rule_version: Mapped[int]
    state: Mapped[str] = mapped_column(String(15))
    submission_key: Mapped[str] = mapped_column(String(128))
    request_digest: Mapped[str] = mapped_column(String(64))
    revision_reason: Mapped[str | None] = mapped_column(String(500))
    source_snapshot: Mapped[dict] = mapped_column(JSONB)
    confirmation: Mapped[dict] = mapped_column(JSONB)
    snapshot: Mapped[dict] = mapped_column(JSONB)
