from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from barberopt.db import Base, Timestamped


class DikidiRun(Base):
    __tablename__ = "dikidi_runs"
    __table_args__ = (
        CheckConstraint("start_date <= end_date", name="ck_dikidi_run_period"),
        CheckConstraint(
            "channel IN ('browser', 'excel')", name="ck_dikidi_run_channel"
        ),
        Index("ix_dikidi_run_coverage", "source_id", "start_date", "end_date"),
    )

    run_id: Mapped[UUID] = mapped_column(ForeignKey("import_runs.id"), primary_key=True)
    source_id: Mapped[UUID] = mapped_column(ForeignKey("external_sources.id"))
    channel: Mapped[str] = mapped_column(String(10))
    start_date: Mapped[date]
    end_date: Mapped[date]
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    sections: Mapped[dict[str, str]] = mapped_column(JSONB)
    counts: Mapped[dict[str, int]] = mapped_column(JSONB)
    evidence: Mapped[dict | None] = mapped_column(JSONB)


class DikidiProfile(Timestamped, Base):
    __tablename__ = "dikidi_profiles"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('employee', 'service')", name="ck_dikidi_profile_kind"
        ),
    )

    source_id: Mapped[UUID] = mapped_column(
        ForeignKey("external_sources.id"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(12), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    details: Mapped[dict] = mapped_column(JSONB)


class DikidiExcelEmployeeAlias(Base):
    __tablename__ = "dikidi_excel_employee_aliases"
    __table_args__ = (
        CheckConstraint("kind = 'employee'", name="ck_dikidi_excel_alias_kind"),
        UniqueConstraint("source_id", "header", name="uq_dikidi_excel_alias_header"),
        ForeignKeyConstraint(
            ("source_id", "kind", "employee_external_id"),
            (
                "external_identities.source_id",
                "external_identities.kind",
                "external_identities.external_id",
            ),
            name="fk_dikidi_excel_alias_employee",
        ),
    )

    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    employee_external_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    kind: Mapped[str] = mapped_column(String(12), server_default="employee")
    header: Mapped[str] = mapped_column(String(160))


class DikidiCategoryRule(Base):
    __tablename__ = "dikidi_category_rules"
    __table_args__ = (
        CheckConstraint(
            "category IN ('haircut', 'beard', 'head_camouflage', 'beard_camouflage', "
            "'combo', 'other')",
            name="ck_dikidi_service_category",
        ),
    )

    source_id: Mapped[UUID] = mapped_column(
        ForeignKey("external_sources.id"), primary_key=True
    )
    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    category: Mapped[str] = mapped_column(String(20))


class DikidiScheduleDay(Base):
    __tablename__ = "dikidi_schedule_days"

    source_id: Mapped[UUID] = mapped_column(
        ForeignKey("external_sources.id"), primary_key=True
    )
    employee_external_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    day: Mapped[date] = mapped_column(primary_key=True)
    day_off: Mapped[bool]
    intervals: Mapped[list[dict[str, str]]] = mapped_column(JSONB)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DikidiVisit(Timestamped, Base):
    __tablename__ = "dikidi_visits"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "employee_id", "branch_id"),
            (
                "employee_branches.organization_id",
                "employee_branches.employee_id",
                "employee_branches.branch_id",
            ),
            name="fk_dikidi_visit_employee_branch",
        ),
        CheckConstraint(
            "status IN ('planned', 'confirmed', 'arrived', 'completed', "
            "'no_show', 'cancelled', 'removed', 'unknown')",
            name="ck_dikidi_visit_status",
        ),
        CheckConstraint(
            "ends_at IS NULL OR starts_at < ends_at", name="ck_dikidi_visit_interval"
        ),
        CheckConstraint(
            "channel IN ('browser', 'excel')", name="ck_dikidi_visit_channel"
        ),
        CheckConstraint("revision >= 1", name="ck_dikidi_visit_revision"),
        Index("ix_dikidi_visit_employee_day", "source_id", "employee_id", "day"),
    )

    source_id: Mapped[UUID] = mapped_column(
        ForeignKey("external_sources.id"), primary_key=True
    )
    external_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    organization_id: Mapped[UUID]
    branch_id: Mapped[UUID]
    employee_id: Mapped[UUID]
    day: Mapped[date]
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(10))
    services: Mapped[list[dict]] = mapped_column(JSONB)
    evidence: Mapped[dict | None] = mapped_column(JSONB)
    amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    discount_minor: Mapped[int | None] = mapped_column(BigInteger)
    channel: Mapped[str] = mapped_column(String(10))
    revision: Mapped[int]
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DikidiReview(Timestamped, Base):
    __tablename__ = "dikidi_reviews"

    source_id: Mapped[UUID] = mapped_column(
        ForeignKey("external_sources.id"), primary_key=True
    )
    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    day: Mapped[date]
    reason: Mapped[str] = mapped_column(String(40))
    details: Mapped[dict] = mapped_column(JSONB)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DikidiRevision(Base):
    __tablename__ = "dikidi_revisions"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('visit', 'schedule')", name="ck_dikidi_revision_kind"
        ),
        Index("ix_dikidi_revision_item", "source_id", "kind", "external_key"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    source_id: Mapped[UUID] = mapped_column(ForeignKey("external_sources.id"))
    run_id: Mapped[UUID] = mapped_column(ForeignKey("import_runs.id"))
    kind: Mapped[str] = mapped_column(String(12))
    external_key: Mapped[str] = mapped_column(String(200))
    happened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    snapshot: Mapped[dict] = mapped_column(JSONB)
