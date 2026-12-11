"""Transaction-local financial journal writer and scoped projections."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, exists, select
from sqlalchemy.orm import Session, aliased

from barberopt.errors import APIError
from barberopt.finance.balances import FinanceBalance, fold_balance
from barberopt.finance.models import MAX_FINANCE_AMOUNT, FinanceOperation
from barberopt.inventory.access import lock_inventory
from barberopt.scheduling.workday_models import WorkdayViolation

type OperationKind = Literal[
    "accrual", "accrual_delta", "payout", "adjustment", "opening", "reversal"
]


def find_replay(
    session: Session,
    *,
    organization_id: UUID,
    employee_id: UUID,
    idempotency_key: str,
    request_digest: str,
) -> FinanceOperation | None:
    row = session.scalar(
        select(FinanceOperation).where(
            FinanceOperation.organization_id == organization_id,
            FinanceOperation.idempotency_key == idempotency_key,
        )
    )
    if row is not None and (
        row.request_digest != request_digest or row.employee_id != employee_id
    ):
        raise APIError(
            409, "finance_request_conflict", "этот ключ уже связан с другой операцией"
        )
    return row


def append_operation(
    session: Session,
    *,
    organization_id: UUID,
    employee_id: UUID,
    kind: OperationKind,
    amount_kopecks: int,
    effective_at: datetime,
    actor_account_id: UUID,
    idempotency_key: str,
    request_digest: str,
    reason: str | None = None,
    branch_id: UUID | None = None,
    workday_id: UUID | None = None,
    report_version: int | None = None,
    period_starts_at: datetime | None = None,
    period_ends_at: datetime | None = None,
    violation_id: UUID | None = None,
    related_operation_id: UUID | None = None,
    ordinary_reward_kopecks: int | None = None,
    camouflage_reward_kopecks: int | None = None,
    sale_reward_kopecks: int | None = None,
    tips_kopecks: int | None = None,
    payout_total_kopecks: int | None = None,
    payout_settlement_kopecks: int | None = None,
    payout_advance_kopecks: int | None = None,
) -> FinanceOperation:
    """Append a trusted business operation without committing the caller's transaction."""
    lock_inventory(session, organization_id)
    existing = find_replay(
        session,
        organization_id=organization_id,
        employee_id=employee_id,
        idempotency_key=idempotency_key,
        request_digest=request_digest,
    )
    if existing is not None:
        return existing
    if type(amount_kopecks) is not int or abs(amount_kopecks) > MAX_FINANCE_AMOUNT:
        raise APIError(
            422, "finance_amount_invalid", "проверьте сумму в целых копейках"
        )
    last = session.scalar(
        select(FinanceOperation.sequence)
        .where(
            FinanceOperation.organization_id == organization_id,
            FinanceOperation.employee_id == employee_id,
        )
        .order_by(FinanceOperation.sequence.desc())
        .limit(1)
    )
    row = FinanceOperation(
        organization_id=organization_id,
        employee_id=employee_id,
        sequence=(last or 0) + 1,
        kind=kind,
        amount_kopecks=amount_kopecks,
        effective_at=effective_at,
        actor_account_id=actor_account_id,
        idempotency_key=idempotency_key,
        request_digest=request_digest,
        reason=reason,
        branch_id=branch_id,
        workday_id=workday_id,
        report_version=report_version,
        period_starts_at=period_starts_at,
        period_ends_at=period_ends_at,
        violation_id=violation_id,
        related_operation_id=related_operation_id,
        ordinary_reward_kopecks=ordinary_reward_kopecks,
        camouflage_reward_kopecks=camouflage_reward_kopecks,
        sale_reward_kopecks=sale_reward_kopecks,
        tips_kopecks=tips_kopecks,
        payout_total_kopecks=payout_total_kopecks,
        payout_settlement_kopecks=payout_settlement_kopecks,
        payout_advance_kopecks=payout_advance_kopecks,
    )
    session.add(row)
    session.flush()
    return row


def account_balance(
    session: Session, *, organization_id: UUID, employee_id: UUID
) -> FinanceBalance:
    return fold_balance(
        session.scalars(
            select(FinanceOperation).where(
                FinanceOperation.organization_id == organization_id,
                FinanceOperation.employee_id == employee_id,
            )
        )
    )


def pending_violation_reversals(
    session: Session, *, organization_id: UUID, employee_id: UUID | None = None
) -> list[FinanceOperation]:
    """A cancelled workforce violation may await a founder's financial correction."""
    table = FinanceOperation
    reversal = aliased(table)
    statement = (
        select(table)
        .join(
            WorkdayViolation,
            and_(
                WorkdayViolation.organization_id == table.organization_id,
                WorkdayViolation.workday_id == table.workday_id,
                WorkdayViolation.id == table.violation_id,
            ),
        )
        .where(
            table.organization_id == organization_id,
            WorkdayViolation.cancelled_at.is_not(None),
            ~exists().where(
                reversal.organization_id == table.organization_id,
                reversal.kind == "reversal",
                reversal.related_operation_id == table.id,
            ),
        )
        .order_by(table.employee_id, table.sequence)
    )
    if employee_id is not None:
        statement = statement.where(table.employee_id == employee_id)
    return list(session.scalars(statement))
