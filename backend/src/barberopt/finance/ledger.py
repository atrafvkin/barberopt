"""Transaction-local financial journal writer and scoped projections."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import and_, exists, select
from sqlalchemy.orm import Session, aliased

from barberopt.auth.models import Account, Role
from barberopt.errors import APIError, unauthorized
from barberopt.finance.balances import FinanceBalance, fold_balance
from barberopt.finance.models import MAX_FINANCE_AMOUNT, FinanceOperation
from barberopt.finance.mutation_schemas import (
    AdjustmentInput,
    OpeningInput,
    OperationKind,
    PayoutInput,
    PayoutMode,
    PayoutPreview,
    PostPayout,
    ReverseInput,
)
from barberopt.inventory.access import lock_inventory
from barberopt.scheduling.workday_models import (
    Workday,
    WorkdayCorrection,
    WorkdayViolation,
)
from barberopt.staff.models import Employee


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


def _lock_owner(session: Session, account: Account) -> None:
    if account.disabled_at is not None:
        raise unauthorized()
    if account.role != Role.OWNER:
        raise APIError(403, "finance_forbidden", "недостаточно финансовых полномочий")
    lock_inventory(session, account.organization_id)


def _owner_employee(session: Session, account: Account, employee_id: UUID) -> None:
    _lock_owner(session, account)
    if (
        session.scalar(
            select(Employee.id).where(
                Employee.organization_id == account.organization_id,
                Employee.id == employee_id,
            )
        )
        is None
    ):
        raise APIError(
            404, "finance_employee_unavailable", "финансовый счёт недоступен"
        )


def _effective_at(value: datetime | None) -> datetime:
    now = datetime.now(UTC)
    if value is None:
        return now
    if value > now:
        raise APIError(
            422, "finance_effective_at_future", "укажите состоявшуюся дату операции"
        )
    return value


def _digest(*parts: object) -> str:
    material = json.dumps(
        parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return sha256(material.encode()).hexdigest()


def _quote_fields(request: PayoutInput) -> dict:
    return request.model_dump(
        mode="json", include={"amount_kopecks", "effective_at", "comment"}
    )


def _payout_quote(
    session: Session,
    account: Account,
    employee_id: UUID,
    request: PayoutInput,
    mode: PayoutMode,
) -> PayoutPreview:
    current = account_balance(
        session, organization_id=account.organization_id, employee_id=employee_id
    )
    paid = request.amount_kopecks
    settlement = min(current.due_kopecks, paid)
    advance = paid - settlement
    after = replace(
        current,
        revision=current.revision + 1,
        balance_kopecks=current.balance_kopecks - paid,
        due_kopecks=current.due_kopecks - settlement,
        advance_kopecks=current.advance_kopecks + advance,
    )
    token = _digest(
        "payout-preview",
        account.organization_id,
        account.id,
        employee_id,
        mode,
        _quote_fields(request),
        current.revision,
        settlement,
        advance,
    )
    return PayoutPreview(
        preview_token=token,
        payout_total_kopecks=paid,
        payout_settlement_kopecks=settlement,
        payout_advance_kopecks=advance,
        balance=current,
        projected_balance=after,
    )


def _require_advance(mode: PayoutMode, preview: PayoutPreview) -> None:
    if mode == "advance" and preview.payout_advance_kopecks == 0:
        raise APIError(
            409, "finance_advance_absent", "в этой выплате нет авансовой части"
        )


def preview_payout(
    session: Session,
    account: Account,
    employee_id: UUID,
    request: PayoutInput,
    *,
    mode: PayoutMode,
) -> PayoutPreview:
    _owner_employee(session, account, employee_id)
    _effective_at(request.effective_at)
    preview = _payout_quote(session, account, employee_id, request, mode)
    _require_advance(mode, preview)
    return preview


def post_payout(
    session: Session,
    account: Account,
    employee_id: UUID,
    request: PostPayout,
    *,
    mode: PayoutMode,
) -> FinanceOperation:
    _owner_employee(session, account, employee_id)
    key = f"request:{request.key}"
    confirmed_advance = request.confirmed_advance_kopecks or 0
    digest = _digest(
        "payout",
        account.id,
        employee_id,
        mode,
        _quote_fields(request),
        confirmed_advance,
    )
    replay = find_replay(
        session,
        organization_id=account.organization_id,
        employee_id=employee_id,
        idempotency_key=key,
        request_digest=digest,
    )
    if replay is not None:
        return replay
    preview = _payout_quote(session, account, employee_id, request, mode)
    if request.preview_token != preview.preview_token:
        raise APIError(409, "finance_preview_stale", "обновите предпросмотр выплаты")
    _require_advance(mode, preview)
    if confirmed_advance != preview.payout_advance_kopecks:
        raise APIError(
            409,
            "finance_advance_confirmation_required",
            "подтвердите точную сумму авансовой части",
            details={"payout_advance_kopecks": preview.payout_advance_kopecks},
        )
    return append_operation(
        session,
        organization_id=account.organization_id,
        employee_id=employee_id,
        kind="payout",
        amount_kopecks=-request.amount_kopecks,
        effective_at=_effective_at(request.effective_at),
        actor_account_id=account.id,
        idempotency_key=key,
        request_digest=digest,
        reason=request.comment,
        payout_total_kopecks=preview.payout_total_kopecks,
        payout_settlement_kopecks=preview.payout_settlement_kopecks,
        payout_advance_kopecks=preview.payout_advance_kopecks,
    )


def post_opening(
    session: Session, account: Account, employee_id: UUID, request: OpeningInput
) -> FinanceOperation:
    _owner_employee(session, account, employee_id)
    key = f"request:{request.key}"
    digest = _digest(
        "opening",
        account.id,
        employee_id,
        request.model_dump(mode="json", exclude={"key"}),
    )
    replay = find_replay(
        session,
        organization_id=account.organization_id,
        employee_id=employee_id,
        idempotency_key=key,
        request_digest=digest,
    )
    if replay is not None:
        return replay
    if (
        session.scalar(
            select(FinanceOperation.sequence)
            .where(
                FinanceOperation.organization_id == account.organization_id,
                FinanceOperation.employee_id == employee_id,
            )
            .limit(1)
        )
        is not None
    ):
        raise APIError(
            409,
            "finance_opening_already_started",
            "начальное состояние вносится первым",
        )
    return append_operation(
        session,
        organization_id=account.organization_id,
        employee_id=employee_id,
        kind="opening",
        amount_kopecks=request.balance_kopecks,
        effective_at=_effective_at(request.effective_at),
        actor_account_id=account.id,
        idempotency_key=key,
        request_digest=digest,
        reason=request.reason,
    )


def _violation_workday(
    session: Session, organization_id: UUID, employee_id: UUID, request: AdjustmentInput
) -> Workday | None:
    if request.violation_id is None:
        return None
    pair = session.execute(
        select(WorkdayViolation, Workday)
        .join(
            Workday,
            and_(
                Workday.organization_id == WorkdayViolation.organization_id,
                Workday.id == WorkdayViolation.workday_id,
            ),
        )
        .where(
            WorkdayViolation.organization_id == organization_id,
            WorkdayViolation.id == request.violation_id,
            Workday.employee_id == employee_id,
        )
    ).one_or_none()
    if pair is None:
        raise APIError(404, "finance_violation_unavailable", "нарушение недоступно")
    violation, day = pair
    if violation.status != "confirmed":
        raise APIError(
            409, "finance_violation_unconfirmed", "нужно подтверждённое нарушение"
        )
    if request.amount_kopecks >= 0:
        raise APIError(
            422, "finance_violation_amount", "укажите отрицательную корректировку"
        )
    if violation.kind == "late":
        proposal = session.scalar(
            select(WorkdayCorrection).where(
                WorkdayCorrection.organization_id == organization_id,
                WorkdayCorrection.workday_id == day.id,
                WorkdayCorrection.violation_id == violation.id,
                WorkdayCorrection.cancelled_at.is_(None),
            )
        )
        if proposal is None or request.amount_kopecks != -proposal.amount_kopecks:
            raise APIError(
                422,
                "finance_violation_amount",
                "сумма должна совпадать с действующим предложением",
            )
    if (
        session.scalar(
            select(FinanceOperation.id).where(
                FinanceOperation.organization_id == organization_id,
                FinanceOperation.violation_id == request.violation_id,
            )
        )
        is not None
    ):
        raise APIError(
            409,
            "finance_violation_already_adjusted",
            "корректировка по этому нарушению уже проведена",
        )
    return day


def post_adjustment(
    session: Session, account: Account, employee_id: UUID, request: AdjustmentInput
) -> FinanceOperation:
    _owner_employee(session, account, employee_id)
    key = f"request:{request.key}"
    digest = _digest(
        "adjustment",
        account.id,
        employee_id,
        request.model_dump(mode="json", exclude={"key"}),
    )
    replay = find_replay(
        session,
        organization_id=account.organization_id,
        employee_id=employee_id,
        idempotency_key=key,
        request_digest=digest,
    )
    if replay is not None:
        return replay
    if not request.amount_kopecks:
        raise APIError(
            422, "finance_amount_invalid", "укажите ненулевую сумму корректировки"
        )
    day = _violation_workday(session, account.organization_id, employee_id, request)
    return append_operation(
        session,
        organization_id=account.organization_id,
        employee_id=employee_id,
        kind="adjustment",
        amount_kopecks=request.amount_kopecks,
        effective_at=_effective_at(request.effective_at),
        actor_account_id=account.id,
        idempotency_key=key,
        request_digest=digest,
        reason=request.reason,
        branch_id=day.branch_id if day is not None else None,
        workday_id=day.id if day is not None else None,
        violation_id=request.violation_id,
    )


def reverse_operation(
    session: Session, account: Account, operation_id: UUID, request: ReverseInput
) -> FinanceOperation:
    _lock_owner(session, account)
    table = FinanceOperation
    source = session.scalar(
        select(table).where(
            table.organization_id == account.organization_id, table.id == operation_id
        )
    )
    if source is None:
        raise APIError(
            404, "finance_operation_unavailable", "финансовая операция недоступна"
        )
    key = f"request:{request.key}"
    digest = _digest(
        "reversal",
        account.id,
        source.id,
        request.model_dump(mode="json", exclude={"key"}),
    )
    replay = find_replay(
        session,
        organization_id=account.organization_id,
        employee_id=source.employee_id,
        idempotency_key=key,
        request_digest=digest,
    )
    if replay is not None:
        return replay
    if source.kind == "reversal":
        raise APIError(
            409,
            "finance_reversal_unsupported",
            "компенсирующая операция уже исправляет исходную запись",
        )
    if source.kind not in {"payout", "adjustment", "opening"}:
        raise APIError(
            409,
            "finance_reversal_unsupported",
            "для начислений используйте новую версию отчёта",
        )
    if (
        session.scalar(
            select(table.id).where(
                table.organization_id == account.organization_id,
                table.kind == "reversal",
                table.related_operation_id == operation_id,
            )
        )
        is not None
    ):
        raise APIError(
            409,
            "finance_operation_already_reversed",
            "компенсирующая операция уже проведена",
        )
    at = _effective_at(request.effective_at)
    if at < source.effective_at:
        raise APIError(
            422,
            "finance_reversal_date",
            "дата компенсации предшествует исходной операции",
        )
    return append_operation(
        session,
        organization_id=account.organization_id,
        employee_id=source.employee_id,
        kind="reversal",
        amount_kopecks=-source.amount_kopecks,
        effective_at=at,
        actor_account_id=account.id,
        idempotency_key=key,
        request_digest=digest,
        reason=request.reason,
        branch_id=source.branch_id,
        workday_id=source.workday_id,
        related_operation_id=source.id,
    )
