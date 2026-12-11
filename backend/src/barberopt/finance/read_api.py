"""Organization finance for owners and a separate account view for masters."""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from barberopt.auth.dependencies import CurrentAccount, OwnerAccount
from barberopt.auth.models import Account, Role
from barberopt.db import DatabaseSession
from barberopt.errors import APIError
from barberopt.finance.analytics_ledger import (
    ledger_activity,
    ledger_csv,
    ledger_list,
    master_list,
    master_view,
    network_balances,
    reconcile,
    require_branch,
    require_employee,
)
from barberopt.finance.analytics_reports import (
    ReadScope,
    earnings_summary,
    report_reads,
    resolve_period,
)
from barberopt.finance.read_schemas import (
    CardFilter,
    DetailFilter,
    EarningsFilter,
    ExportFilter,
    FactFilter,
    FinanceOverview,
    LedgerEntry,
    LedgerFilter,
    MasterCard,
    MasterFilter,
    MasterPage,
    OverviewFilter,
    OwnerEarningsFilter,
    OwnerLedgerFilter,
    Page,
    PeriodEarnings,
    Reconciliation,
    ReconciliationFilter,
    SelfCard,
    ShiftEarnings,
)
from barberopt.organizations.models import Organization
from barberopt.scheduling.report_schemas import ServiceCategory


def _consistent_snapshot(session: DatabaseSession) -> None:
    # Router dependencies are executed before auth and handlers. All SQL for the
    # request reads the same PostgreSQL snapshot without locking the writers.
    session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))


def _master_account(account: CurrentAccount) -> Account:
    if account.role != Role.MASTER or account.employee_id is None:
        raise APIError(403, "forbidden", "требуется учётная запись мастера")
    return account


MasterAccount = Annotated[Account, Depends(_master_account)]
router = APIRouter(
    prefix="/finance",
    tags=["финансовый учёт"],
    dependencies=[Depends(_consistent_snapshot)],
)


def _scope(
    session: Session,
    account: Account,
    *,
    employee_id: UUID | None = None,
    filters: FactFilter | None = None,
    category: ServiceCategory | None = None,
    now: datetime | None = None,
) -> ReadScope:
    if account.role == Role.MASTER:
        employee_id = account.employee_id
    elif employee_id is not None:
        require_employee(session, account.organization_id, employee_id)
    branch_id = filters.branch_id if filters else None
    if branch_id is not None and account.role == Role.OWNER:
        require_branch(session, account.organization_id, branch_id)
    timezone = session.get(Organization, account.organization_id).timezone
    return ReadScope(
        organization_id=account.organization_id,
        timezone=timezone,
        employee_id=employee_id,
        branch_id=branch_id,
        period=resolve_period(filters, timezone, now=now) if filters else None,
        category=filters.category if filters else category,
        report_status=filters.report_status if filters else None,
    )


def _period_earnings(
    session: Session, scope: ReadScope, filters: CardFilter
) -> PeriodEarnings:
    summary, branches = earnings_summary(session, scope)
    return PeriodEarnings(
        period=scope.period,
        branch_id=scope.branch_id,
        category=scope.category,
        report_status=scope.report_status,
        operation_kind=filters.operation_kind,
        earnings=summary,
        branches=branches,
        ledger_activity=ledger_activity(session, scope, filters.operation_kind),
    )


@router.get("/overview", summary="финансовый обзор организации")
def overview(
    filters: Annotated[OverviewFilter, Query()],
    account: OwnerAccount,
    session: DatabaseSession,
) -> FinanceOverview:
    scope = _scope(session, account, employee_id=filters.employee_id, filters=filters)
    return FinanceOverview(
        **_period_earnings(session, scope, filters).model_dump(),
        employee_id=scope.employee_id,
        all_time_balance_for_scoped_employees=network_balances(session, scope),
    )


@router.get("/masters", summary="мастера и их текущие балансы")
def masters(
    filters: Annotated[MasterFilter, Query()],
    account: OwnerAccount,
    session: DatabaseSession,
) -> MasterPage:
    if filters.branch_id is not None:
        require_branch(session, account.organization_id, filters.branch_id)
    return master_list(session, account.organization_id, filters)


@router.get("/masters/{employee_id}", summary="финансовая карточка мастера")
def master_card(
    employee_id: UUID,
    filters: Annotated[CardFilter, Query()],
    account: OwnerAccount,
    session: DatabaseSession,
) -> MasterCard:
    scope = _scope(session, account, employee_id=employee_id, filters=filters)
    return MasterCard(
        **_period_earnings(session, scope, filters).model_dump(),
        master=master_view(session, scope.organization_id, employee_id),
    )


def _shift_page(
    session: Session, scope: ReadScope, page: EarningsFilter
) -> Page[ShiftEarnings]:
    rows = list(report_reads(session, scope, offset=page.offset, limit=page.limit + 1))
    return Page[ShiftEarnings](
        offset=page.offset,
        limit=page.limit,
        next_offset=page.offset + page.limit if len(rows) > page.limit else None,
        items=[row.view for row in rows[: page.limit]],
    )


def _shift_detail(
    session: Session, scope: ReadScope, workday_id: UUID
) -> ShiftEarnings:
    row = next(report_reads(session, scope, workday_id=workday_id, limit=1), None)
    if row is None:
        raise APIError(404, "finance_workday_not_found", "смена недоступна")
    return row.view


@router.get("/earnings", summary="начисления, подтверждённые отчёты и сверки по сменам")
def earnings(
    filters: Annotated[OwnerEarningsFilter, Query()],
    account: OwnerAccount,
    session: DatabaseSession,
) -> Page[ShiftEarnings]:
    return _shift_page(
        session,
        _scope(session, account, employee_id=filters.employee_id, filters=filters),
        filters,
    )


@router.get("/earnings/{workday_id}", summary="денежные результаты отдельной смены")
def earnings_detail(
    workday_id: UUID,
    filters: Annotated[DetailFilter, Query()],
    account: OwnerAccount,
    session: DatabaseSession,
) -> ShiftEarnings:
    return _shift_detail(
        session, _scope(session, account, category=filters.category), workday_id
    )


@router.get("/ledger", summary="финансовый журнал организации")
def ledger(
    filters: Annotated[OwnerLedgerFilter, Query()],
    account: OwnerAccount,
    session: DatabaseSession,
) -> Page[LedgerEntry]:
    return ledger_list(
        session,
        _scope(session, account, employee_id=filters.employee_id, filters=filters),
        filters,
    )


@router.get(
    "/ledger.csv",
    summary="выгрузка выбранных операций",
    response_class=Response,
    responses={
        200: {
            "content": {"text/csv": {"schema": {"type": "string"}}},
            "headers": {
                "X-Next-Offset": {
                    "schema": {"type": "integer"},
                    "description": "смещение следующей страницы",
                }
            },
        }
    },
)
def export_ledger(
    filters: Annotated[ExportFilter, Query()],
    account: OwnerAccount,
    session: DatabaseSession,
) -> Response:
    content, next_offset = ledger_csv(
        session,
        _scope(session, account, employee_id=filters.employee_id, filters=filters),
        filters,
    )
    headers = {"Content-Disposition": 'attachment; filename="finance-ledger.csv"'}
    if next_offset is not None:
        headers["X-Next-Offset"] = str(next_offset)
    return Response(content=content, media_type="text/csv", headers=headers)


@router.get("/reconciliation", summary="сверка журнала, версий отчётов и балансов")
def reconciliation(
    filters: Annotated[ReconciliationFilter, Query()],
    account: OwnerAccount,
    session: DatabaseSession,
) -> Reconciliation:
    return reconcile(
        session,
        _scope(session, account, employee_id=filters.employee_id),
        offset=filters.offset,
        limit=filters.limit,
    )


@router.get("/me", summary="личный заработок и текущая сумма к выплате")
def self_card(
    filters: Annotated[CardFilter, Query()],
    account: MasterAccount,
    session: DatabaseSession,
) -> SelfCard:
    now = datetime.now(UTC)
    scope = _scope(session, account, filters=filters, now=now)
    requested = _period_earnings(session, scope, filters)
    standard_periods = []
    selection = filters.model_dump(
        exclude={"period", "anchor_date", "start_date", "end_date"}
    )
    for kind in ("day", "week", "month"):
        standard_filter = CardFilter(period=kind, **selection)
        standard_scope = _scope(session, account, filters=standard_filter, now=now)
        standard_periods.append(
            requested
            if standard_scope.period == requested.period
            else _period_earnings(session, standard_scope, standard_filter)
        )
    return SelfCard(
        **requested.model_dump(),
        master=master_view(session, scope.organization_id, scope.employee_id),
        standard_periods=standard_periods,
    )


@router.get("/me/earnings", summary="история собственного заработка по сменам")
def self_earnings(
    filters: Annotated[EarningsFilter, Query()],
    account: MasterAccount,
    session: DatabaseSession,
) -> Page[ShiftEarnings]:
    return _shift_page(session, _scope(session, account, filters=filters), filters)


@router.get("/me/earnings/{workday_id}", summary="детали собственной смены")
def self_earnings_detail(
    workday_id: UUID,
    filters: Annotated[DetailFilter, Query()],
    account: MasterAccount,
    session: DatabaseSession,
) -> ShiftEarnings:
    return _shift_detail(
        session, _scope(session, account, category=filters.category), workday_id
    )


@router.get("/me/ledger", summary="личная история начислений, выплат и корректировок")
def self_ledger(
    filters: Annotated[LedgerFilter, Query()],
    account: MasterAccount,
    session: DatabaseSession,
) -> Page[LedgerEntry]:
    return ledger_list(session, _scope(session, account, filters=filters), filters)
