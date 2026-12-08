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
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from barberopt.db import Base, Timestamped


class ExternalSource(Timestamped, Base):
    __tablename__ = "external_sources"
    __table_args__ = (
        UniqueConstraint("organization_id", "key", name="uq_external_source_org_key"),
        ForeignKeyConstraint(
            ("organization_id", "branch_id"),
            ("branches.organization_id", "branches.id"),
            name="fk_external_source_branch",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id"))
    branch_id: Mapped[UUID | None]
    key: Mapped[str] = mapped_column(String(80))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ServiceReference(Timestamped, Base):
    __tablename__ = "service_references"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id"))
    name: Mapped[str] = mapped_column(String(160))
    category: Mapped[str] = mapped_column(String(40))


class ExternalIdentity(Timestamped, Base):
    __tablename__ = "external_identities"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('branch', 'employee', 'service', 'shift')",
            name="ck_external_identity_kind",
        ),
        UniqueConstraint(
            "source_id", "kind", "internal_id", name="uq_external_identity_local"
        ),
    )

    source_id: Mapped[UUID] = mapped_column(
        ForeignKey("external_sources.id"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(12), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    internal_id: Mapped[UUID]
    payload_digest: Mapped[str] = mapped_column(String(64))


class ImportRun(Base):
    __tablename__ = "import_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('success', 'empty', 'partial', 'error')",
            name="ck_import_run_status",
        ),
        CheckConstraint(
            "(status = 'error') = (error_code IS NOT NULL)", name="ck_import_run_error"
        ),
        CheckConstraint("finished_at >= started_at", name="ck_import_run_time"),
        Index("ix_import_run_source_started", "source_id", "started_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    source_id: Mapped[UUID] = mapped_column(ForeignKey("external_sources.id"))
    status: Mapped[str] = mapped_column(String(7))
    error_code: Mapped[str | None] = mapped_column(String(40))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created: Mapped[int]
    linked: Mapped[int]
    updated: Mapped[int]
    unchanged: Mapped[int]
    changes: Mapped[list[dict[str, str | None]]] = mapped_column(JSONB)
