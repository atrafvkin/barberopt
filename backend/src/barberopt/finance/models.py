"""Append-only financial operations for one account per organization and employee."""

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
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from barberopt.db import Base

MAX_FINANCE_AMOUNT = 9_007_199_254_740_991


class FinanceOperation(Base):
    __tablename__ = "finance_operations"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "employee_id", "id", name="uq_finance_operation_scope_id"
        ),
        UniqueConstraint(
            "organization_id",
            "employee_id",
            "sequence",
            name="uq_finance_operation_sequence",
        ),
        UniqueConstraint(
            "organization_id", "idempotency_key", name="uq_finance_operation_request"
        ),
        UniqueConstraint(
            "organization_id",
            "workday_id",
            "report_version",
            name="uq_finance_report_version",
        ),
        UniqueConstraint(
            "organization_id", "violation_id", name="uq_finance_violation_adjustment"
        ),
        ForeignKeyConstraint(
            ("organization_id", "employee_id"),
            ("employees.organization_id", "employees.id"),
            name="fk_finance_operation_employee",
        ),
        ForeignKeyConstraint(
            ("organization_id", "actor_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_finance_operation_actor",
        ),
        ForeignKeyConstraint(
            ("organization_id", "branch_id", "employee_id", "workday_id"),
            (
                "workdays.organization_id",
                "workdays.branch_id",
                "workdays.employee_id",
                "workdays.id",
            ),
            name="fk_finance_operation_workday",
        ),
        ForeignKeyConstraint(
            ("organization_id", "workday_id", "report_version"),
            (
                "workday_report_versions.organization_id",
                "workday_report_versions.workday_id",
                "workday_report_versions.version",
            ),
            name="fk_finance_operation_report",
        ),
        ForeignKeyConstraint(
            ("organization_id", "workday_id", "violation_id"),
            (
                "workday_violations.organization_id",
                "workday_violations.workday_id",
                "workday_violations.id",
            ),
            name="fk_finance_operation_violation",
        ),
        ForeignKeyConstraint(
            ("organization_id", "employee_id", "related_operation_id"),
            (
                "finance_operations.organization_id",
                "finance_operations.employee_id",
                "finance_operations.id",
            ),
            name="fk_finance_operation_related",
        ),
        CheckConstraint(
            "kind IN ('accrual', 'accrual_delta', 'payout', 'adjustment', 'opening', 'reversal')",
            name="ck_finance_operation_kind",
        ),
        CheckConstraint(
            f"amount_kopecks BETWEEN -{MAX_FINANCE_AMOUNT} AND {MAX_FINANCE_AMOUNT} "
            "AND (kind <> 'adjustment' OR amount_kopecks <> 0) "
            "AND (kind <> 'accrual' OR amount_kopecks >= 0) "
            "AND (kind <> 'opening' OR sequence = 1)",
            name="ck_finance_operation_amount",
        ),
        CheckConstraint(
            "sequence > 0 AND effective_at <= recorded_at "
            "AND idempotency_key ~ '^[A-Za-z0-9._:-]{1,160}$' "
            "AND request_digest ~ '^[a-f0-9]{64}$'",
            name="ck_finance_operation_request",
        ),
        CheckConstraint(
            "(workday_id IS NULL) = (branch_id IS NULL) "
            "AND (violation_id IS NULL OR "
            "(kind = 'adjustment' AND workday_id IS NOT NULL AND amount_kopecks < 0)) "
            "AND (kind = 'reversal' OR "
            "((kind IN ('accrual', 'accrual_delta') OR violation_id IS NOT NULL) = (workday_id IS NOT NULL))) "
            "AND ((kind IN ('accrual_delta', 'reversal')) = (related_operation_id IS NOT NULL)) "
            "AND (related_operation_id IS NULL OR related_operation_id <> id) "
            "AND (kind NOT IN ('opening', 'adjustment', 'reversal') OR nullif(btrim(reason), '') IS NOT NULL)",
            name="ck_finance_operation_relation",
        ),
        CheckConstraint(
            "(kind IN ('accrual', 'accrual_delta') AND report_version IS NOT NULL "
            "AND period_starts_at IS NOT NULL AND period_ends_at IS NOT NULL "
            "AND period_starts_at <= period_ends_at "
            "AND ordinary_reward_kopecks IS NOT NULL AND camouflage_reward_kopecks IS NOT NULL "
            "AND sale_reward_kopecks IS NOT NULL AND tips_kopecks IS NOT NULL "
            f"AND ordinary_reward_kopecks BETWEEN -{MAX_FINANCE_AMOUNT} AND {MAX_FINANCE_AMOUNT} "
            f"AND camouflage_reward_kopecks BETWEEN -{MAX_FINANCE_AMOUNT} AND {MAX_FINANCE_AMOUNT} "
            f"AND sale_reward_kopecks BETWEEN -{MAX_FINANCE_AMOUNT} AND {MAX_FINANCE_AMOUNT} "
            f"AND tips_kopecks BETWEEN -{MAX_FINANCE_AMOUNT} AND {MAX_FINANCE_AMOUNT} "
            "AND amount_kopecks = ordinary_reward_kopecks + camouflage_reward_kopecks + sale_reward_kopecks + tips_kopecks "
            "AND (kind = 'accrual_delta' OR least(ordinary_reward_kopecks, camouflage_reward_kopecks, sale_reward_kopecks, tips_kopecks) >= 0)) OR "
            "(kind NOT IN ('accrual', 'accrual_delta') AND report_version IS NULL "
            "AND period_starts_at IS NULL AND period_ends_at IS NULL "
            "AND ordinary_reward_kopecks IS NULL AND camouflage_reward_kopecks IS NULL "
            "AND sale_reward_kopecks IS NULL AND tips_kopecks IS NULL)",
            name="ck_finance_operation_report_data",
        ),
        CheckConstraint(
            "(kind = 'payout' AND payout_total_kopecks IS NOT NULL "
            "AND payout_settlement_kopecks IS NOT NULL AND payout_advance_kopecks IS NOT NULL "
            f"AND payout_total_kopecks BETWEEN 1 AND {MAX_FINANCE_AMOUNT} "
            "AND payout_advance_kopecks BETWEEN 0 AND payout_total_kopecks "
            "AND payout_settlement_kopecks = payout_total_kopecks - payout_advance_kopecks "
            "AND amount_kopecks = -payout_total_kopecks) OR "
            "(kind <> 'payout' AND payout_total_kopecks IS NULL "
            "AND payout_settlement_kopecks IS NULL AND payout_advance_kopecks IS NULL)",
            name="ck_finance_operation_payout",
        ),
        Index(
            "uq_finance_operation_reversal",
            "organization_id",
            "related_operation_id",
            unique=True,
            postgresql_where=text("kind = 'reversal'"),
        ),
        Index("ix_finance_operation_period", "organization_id", "effective_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    employee_id: Mapped[UUID]
    sequence: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(16))
    amount_kopecks: Mapped[int] = mapped_column(BigInteger)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    actor_account_id: Mapped[UUID]
    idempotency_key: Mapped[str] = mapped_column(String(160))
    request_digest: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(String(500))
    branch_id: Mapped[UUID | None]
    workday_id: Mapped[UUID | None]
    report_version: Mapped[int | None]
    period_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    period_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    violation_id: Mapped[UUID | None]
    related_operation_id: Mapped[UUID | None]
    ordinary_reward_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    camouflage_reward_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    sale_reward_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    tips_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    payout_total_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    payout_settlement_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    payout_advance_kopecks: Mapped[int | None] = mapped_column(BigInteger)
