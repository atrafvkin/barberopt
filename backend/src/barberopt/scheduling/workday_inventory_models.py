"""Append-only links to stock history and factual sales awaiting stock reconciliation."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from barberopt.db import Base
from barberopt.inventory.models import MAX_QUANTITY, MAX_RETAIL_PRICE_KOPECKS


class WorkdaySaleShortage(Base):
    __tablename__ = "workday_sale_shortages"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "workday_id", "id", name="uq_workday_shortage_day_id"
        ),
        UniqueConstraint(
            "organization_id", "idempotency_key", name="uq_workday_shortage_key"
        ),
        ForeignKeyConstraint(
            ("organization_id", "branch_id", "employee_id", "workday_id"),
            (
                "workdays.organization_id",
                "workdays.branch_id",
                "workdays.employee_id",
                "workdays.id",
            ),
            name="fk_workday_shortage_day",
        ),
        ForeignKeyConstraint(
            ("organization_id", "product_id"),
            ("inventory_products.organization_id", "inventory_products.id"),
            name="fk_workday_shortage_product",
        ),
        ForeignKeyConstraint(
            ("organization_id", "actor_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_workday_shortage_actor",
        ),
        CheckConstraint(
            f"quantity BETWEEN 1 AND {MAX_QUANTITY} "
            f"AND (gross_kopecks IS NULL OR gross_kopecks BETWEEN 0 AND {MAX_RETAIL_PRICE_KOPECKS}) "
            f"AND (suggested_unit_price_kopecks IS NULL OR "
            f"suggested_unit_price_kopecks BETWEEN 0 AND {MAX_RETAIL_PRICE_KOPECKS})",
            name="ck_workday_shortage_quantity_price",
        ),
        CheckConstraint(
            "length(idempotency_key) > 0 AND length(request_digest) = 64",
            name="ck_workday_shortage_request",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    workday_id: Mapped[UUID]
    branch_id: Mapped[UUID]
    employee_id: Mapped[UUID]
    product_id: Mapped[UUID]
    actor_account_id: Mapped[UUID]
    quantity: Mapped[int]
    gross_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    suggested_unit_price_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    comment: Mapped[str | None] = mapped_column(String(500))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_digest: Mapped[str] = mapped_column(String(64))


class WorkdaySaleLink(Base):
    __tablename__ = "workday_sale_links"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "branch_id", "employee_id", "workday_id"),
            (
                "workdays.organization_id",
                "workdays.branch_id",
                "workdays.employee_id",
                "workdays.id",
            ),
            name="fk_workday_sale_day",
        ),
        ForeignKeyConstraint(
            ("organization_id", "operation_id"),
            ("inventory_operations.organization_id", "inventory_operations.id"),
            name="fk_workday_sale_operation",
        ),
        ForeignKeyConstraint(
            ("organization_id", "workday_id", "shortage_id"),
            (
                "workday_sale_shortages.organization_id",
                "workday_sale_shortages.workday_id",
                "workday_sale_shortages.id",
            ),
            name="fk_workday_sale_shortage",
        ),
        ForeignKeyConstraint(
            ("organization_id", "actor_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_workday_sale_actor",
        ),
        CheckConstraint(
            "source IN ('automatic', 'reported', 'attached', 'reconciled') "
            "AND (source = 'reconciled') = (shortage_id IS NOT NULL)",
            name="ck_workday_sale_source",
        ),
        UniqueConstraint("shortage_id", name="uq_workday_sale_resolution"),
        Index("ix_workday_sale_day", "organization_id", "workday_id"),
    )

    operation_id: Mapped[UUID] = mapped_column(primary_key=True)
    organization_id: Mapped[UUID]
    workday_id: Mapped[UUID]
    branch_id: Mapped[UUID]
    employee_id: Mapped[UUID]
    actor_account_id: Mapped[UUID]
    shortage_id: Mapped[UUID | None]
    source: Mapped[str] = mapped_column(String(12))
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class WorkdayCamouflageLink(Base):
    __tablename__ = "workday_camouflage_links"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "branch_id", "employee_id", "workday_id"),
            (
                "workdays.organization_id",
                "workdays.branch_id",
                "workdays.employee_id",
                "workdays.id",
            ),
            name="fk_workday_camouflage_day",
        ),
        ForeignKeyConstraint(
            ("organization_id", "procedure_id"),
            (
                "inventory_camouflage_procedures.organization_id",
                "inventory_camouflage_procedures.id",
            ),
            name="fk_workday_camouflage_procedure",
        ),
        ForeignKeyConstraint(
            ("organization_id", "actor_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_workday_camouflage_actor",
        ),
        Index("ix_workday_camouflage_day", "organization_id", "workday_id"),
    )

    procedure_id: Mapped[UUID] = mapped_column(primary_key=True)
    organization_id: Mapped[UUID]
    workday_id: Mapped[UUID]
    branch_id: Mapped[UUID]
    employee_id: Mapped[UUID]
    actor_account_id: Mapped[UUID]
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
