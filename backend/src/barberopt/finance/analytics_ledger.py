"""Read the operational ledger and reconcile the same all-time account projection."""

import csv
import io
from datetime import datetime
from itertools import groupby
from unicodedata import category as unicode_category
from uuid import UUID

from sqlalchemy import case, exists, func, or_, select, tuple_
from sqlalchemy.orm import Session, aliased

from barberopt.auth.models import Account, Role
from barberopt.errors import APIError
from barberopt.finance.analytics_reports import (
    ACCRUAL_KINDS,
    REPORT_TO_LEDGER_REWARDS,
    ReadScope,
    accrual_scope,
    report_rows_query,
)
from barberopt.finance.ledger import (
    FinanceBalance,
    fold_balance,
    pending_violation_reversals,
)
from barberopt.finance.models import FinanceOperation
from barberopt.finance.read_schemas import (
    BalanceTotals,
    BalanceView,
    LedgerActivity,
    LedgerEntry,
    LedgerFilter,
    MasterBalance,
    MasterFilter,
    MasterPage,
    OperationKind,
    Page,
    Reconciliation,
    ReconciliationIssue,
)
from barberopt.organizations.models import Branch
from barberopt.scheduling.report_models import WorkdayReportVersion
from barberopt.scheduling.workday_models import Workday
from barberopt.staff.models import Employee, EmployeeBranch


def require_employee(
    session: Session, organization_id: UUID, employee_id: UUID
) -> None:
    found = session.scalar(
        select(Employee.id).where(
            Employee.organization_id == organization_id, Employee.id == employee_id
        )
    )
    if found is None:
        raise APIError(404, "finance_employee_not_found", "сотрудник недоступен")


def require_branch(session: Session, organization_id: UUID, branch_id: UUID) -> None:
    found = session.scalar(
        select(Branch.id).where(
            Branch.organization_id == organization_id, Branch.id == branch_id
        )
    )
    if found is None:
        raise APIError(404, "finance_branch_not_found", "филиал недоступен")


def _scoped_employees(
    organization_id: UUID, employee_id: UUID | None, branch_id: UUID | None
):
    query = select(Employee.id).where(Employee.organization_id == organization_id)
    if employee_id is not None:
        query = query.where(Employee.id == employee_id)
    if branch_id is not None:
        current = exists().where(
            EmployeeBranch.organization_id == Employee.organization_id,
            EmployeeBranch.employee_id == Employee.id,
            EmployeeBranch.branch_id == branch_id,
        )
        worked = exists().where(
            Workday.organization_id == Employee.organization_id,
            Workday.employee_id == Employee.id,
            Workday.branch_id == branch_id,
        )
        query = query.where(or_(current, worked))
    return query


def _employee_views(organization_id: UUID, employee_ids):
    opening = aliased(FinanceOperation, name="opening")
    reversal = aliased(FinanceOperation, name="opening_reversal")
    return (
        select(
            Employee.id,
            Employee.name,
            case(
                (Account.id.is_(None), "not_linked"),
                (Account.disabled_at.is_not(None), "archived"),
                else_="active",
            ).label("login_status"),
            case(
                (opening.id.is_(None), "not_recorded"),
                (reversal.id.is_not(None), "reversed"),
                else_="recorded",
            ).label("opening_status"),
            opening.id.label("opening_operation_id"),
        )
        .outerjoin(
            Account,
            (Account.organization_id == Employee.organization_id)
            & (Account.employee_id == Employee.id)
            & (Account.role == Role.MASTER),
        )
        .outerjoin(
            opening,
            (opening.organization_id == Employee.organization_id)
            & (opening.employee_id == Employee.id)
            & (opening.sequence == 1)
            & (opening.kind == "opening"),
        )
        .outerjoin(
            reversal,
            (reversal.organization_id == Employee.organization_id)
            & (reversal.employee_id == Employee.id)
            & (reversal.kind == "reversal")
            & (reversal.related_operation_id == opening.id),
        )
        .where(
            Employee.organization_id == organization_id, Employee.id.in_(employee_ids)
        )
    )


def _balances(
    session: Session,
    organization_id: UUID,
    employee_ids,
    *,
    invalid_accounts: set[UUID] | None = None,
) -> dict[UUID, FinanceBalance]:
    row = FinanceOperation
    rows = session.scalars(
        select(row)
        .where(
            row.organization_id == organization_id, row.employee_id.in_(employee_ids)
        )
        .order_by(row.employee_id, row.sequence)
        .execution_options(yield_per=500)
    )
    balances = {}
    for employee_id, operations in groupby(
        rows, key=lambda operation: operation.employee_id
    ):
        try:
            balances[employee_id] = fold_balance(operations)
        except (ValueError, KeyError):
            if invalid_accounts is None:
                raise
            invalid_accounts.add(employee_id)
    return balances


def _balance_totals(balances: dict[UUID, FinanceBalance], count: int) -> BalanceTotals:
    return BalanceTotals(
        employee_count=count,
        due_kopecks=sum(item.due_kopecks for item in balances.values()),
        advance_kopecks=sum(item.advance_kopecks for item in balances.values()),
        overpayment_kopecks=sum(item.overpayment_kopecks for item in balances.values()),
        unreconciled_debit_kopecks=sum(
            item.unreconciled_debit_kopecks for item in balances.values()
        ),
    )


def network_balances(session: Session, scope: ReadScope) -> BalanceTotals:
    employees = _scoped_employees(
        scope.organization_id, scope.employee_id, scope.branch_id
    )
    count = session.scalar(select(func.count()).select_from(employees.subquery()))
    return _balance_totals(_balances(session, scope.organization_id, employees), count)


def master_view(
    session: Session, organization_id: UUID, employee_id: UUID
) -> MasterBalance:
    row = session.execute(
        _employee_views(organization_id, (employee_id,))
    ).one_or_none()
    if row is None:
        raise APIError(404, "finance_employee_not_found", "сотрудник недоступен")
    balances = _balances(session, organization_id, (employee_id,))
    return MasterBalance(
        employee_id=row.id,
        name=row.name,
        login_status=row.login_status,
        opening_status=row.opening_status,
        opening_operation_id=row.opening_operation_id,
        balance=BalanceView.model_validate(
            balances.get(employee_id) or fold_balance(())
        ),
    )


def master_list(
    session: Session, organization_id: UUID, filters: MasterFilter
) -> MasterPage:
    employees = _scoped_employees(organization_id, None, filters.branch_id)
    lookup = _employee_views(organization_id, employees).subquery()
    rows = select(lookup)
    if filters.login_status is not None:
        rows = rows.where(lookup.c.login_status == filters.login_status)
    if filters.order == "name_asc":
        total = session.scalar(select(func.count()).select_from(rows.subquery()))
        items = session.execute(
            rows.order_by(func.lower(lookup.c.name), lookup.c.id)
            .offset(filters.offset)
            .limit(filters.limit)
        ).all()
        balances = _balances(session, organization_id, [item.id for item in items])
    else:
        balances = _balances(
            session, organization_id, rows.with_only_columns(lookup.c.id)
        )
        sortable = session.execute(rows).all()
        empty = fold_balance(())
        sortable.sort(
            key=lambda row: (
                -balances.get(row.id, empty).due_kopecks,
                row.name.casefold(),
                row.id,
            )
        )
        total = len(sortable)
        items = sortable[filters.offset : filters.offset + filters.limit]
    return MasterPage(
        offset=filters.offset,
        limit=filters.limit,
        next_offset=filters.offset + filters.limit
        if total > filters.offset + filters.limit
        else None,
        total=total,
        items=[
            MasterBalance(
                employee_id=row.id,
                name=row.name,
                login_status=row.login_status,
                opening_status=row.opening_status,
                opening_operation_id=row.opening_operation_id,
                balance=BalanceView.model_validate(
                    balances.get(row.id) or fold_balance(())
                ),
            )
            for row in items
        ],
    )


def _ledger_selection(scope: ReadScope, operation_kind: OperationKind | None):
    operation = FinanceOperation
    activity_at = case(
        (operation.kind.in_(ACCRUAL_KINDS), operation.period_starts_at),
        else_=operation.effective_at,
    )
    conditions = [operation.organization_id == scope.organization_id]
    if scope.employee_id is not None:
        conditions.append(operation.employee_id == scope.employee_id)
    if scope.branch_id is not None:
        conditions.append(operation.branch_id == scope.branch_id)
    if scope.period is not None:
        conditions.extend(
            (
                activity_at >= scope.period.starts_at,
                activity_at < scope.period.ends_before,
            )
        )
    if operation_kind is not None:
        conditions.append(operation.kind == operation_kind)
    if scope.report_status is not None:
        # Status belongs only to events with a workday. A later report or branch
        # filter never attributes pooled payouts to a workday.
        day_queries, _, _, _ = report_rows_query(
            ReadScope(
                scope.organization_id,
                scope.timezone,
                scope.employee_id,
                scope.branch_id,
                report_status=scope.report_status,
            )
        )
        conditions.append(
            tuple_(
                operation.organization_id,
                operation.employee_id,
                operation.branch_id,
                operation.workday_id,
            ).in_(
                day_queries.with_only_columns(
                    Workday.organization_id,
                    Workday.employee_id,
                    Workday.branch_id,
                    Workday.id,
                )
            )
        )
    category_amount = None
    if scope.category is not None:
        conditions.append(operation.kind.in_(ACCRUAL_KINDS))
        report = WorkdayReportVersion
        category_present = exists().where(
            report.organization_id == operation.organization_id,
            report.workday_id == operation.workday_id,
            report.version == operation.report_version,
            report.snapshot["totals"]["service_quantity_by_category"][
                scope.category
            ].as_integer()
            > 0,
        )
        category_amount = {
            "haircut": operation.ordinary_reward_kopecks,
            "camouflage": operation.camouflage_reward_kopecks,
        }.get(scope.category)
        conditions.append(
            category_present
            if category_amount is None
            else or_(category_present, category_amount != 0)
        )
    return conditions, activity_at, category_amount


def _ledger_rows(session: Session, scope: ReadScope, filters: LedgerFilter, columns):
    operation = FinanceOperation
    conditions, activity_at, category_amount = _ledger_selection(
        scope, filters.operation_kind
    )
    projections = [
        getattr(operation, column)
        for column in columns
        if column not in {"activity_at", "category_amount_kopecks"}
    ]
    projections.append(activity_at.label("activity_at"))
    if category_amount is not None:
        projections.append(category_amount.label("category_amount_kopecks"))
    order = (
        (activity_at.asc(), operation.recorded_at.asc(), operation.id.asc())
        if filters.order == "oldest"
        else (activity_at.desc(), operation.recorded_at.desc(), operation.id.desc())
    )
    return (
        session.execute(
            select(*projections)
            .where(*conditions)
            .order_by(*order)
            .offset(filters.offset)
            .limit(filters.limit + 1)
        )
        .mappings()
        .all()
    )


def ledger_list(
    session: Session, scope: ReadScope, filters: LedgerFilter
) -> Page[LedgerEntry]:
    rows = _ledger_rows(session, scope, filters, tuple(LedgerEntry.model_fields))
    return Page[LedgerEntry](
        offset=filters.offset,
        limit=filters.limit,
        next_offset=filters.offset + filters.limit
        if len(rows) > filters.limit
        else None,
        items=[LedgerEntry.model_validate(row) for row in rows[: filters.limit]],
    )


def _csv_safe(text: str) -> str:
    # Spreadsheet parsers may ignore spaces, BOM and other formatting characters.
    if text.startswith(("\t", "\r", "\n")):
        return "'" + text
    for character in text:
        if character.isspace() or unicode_category(character) in {"Cc", "Cf"}:
            continue
        return "'" + text if character in "=+-@＝＋－＠" else text
    return text


_CSV_COLUMNS = (
    "id",
    "employee_id",
    "kind",
    "amount_kopecks",
    "category_amount_kopecks",
    "payout_total_kopecks",
    "payout_advance_kopecks",
    "effective_at",
    "recorded_at",
    "activity_at",
    "branch_id",
    "workday_id",
    "report_version",
    "related_operation_id",
    "reason",
)


def ledger_csv(
    session: Session, scope: ReadScope, filters: LedgerFilter
) -> tuple[str, int | None]:
    rows = _ledger_rows(session, scope, filters, _CSV_COLUMNS)
    output = io.StringIO(newline="")
    writer = csv.writer(output, quoting=csv.QUOTE_ALL)
    writer.writerow(_CSV_COLUMNS)
    for row in rows[: filters.limit]:
        values = dict(row)
        if values["reason"] is not None:
            values["reason"] = _csv_safe(values["reason"])
        writer.writerow(
            value.isoformat() if isinstance(value, datetime) else value
            for value in (values.get(column) for column in _CSV_COLUMNS)
        )
    return output.getvalue(), filters.offset + filters.limit if len(
        rows
    ) > filters.limit else None


def ledger_activity(
    session: Session, scope: ReadScope, kind: OperationKind | None
) -> LedgerActivity:
    operation = FinanceOperation
    original = aliased(FinanceOperation)
    conditions, _, _ = _ledger_selection(scope, kind)
    result = (
        session.execute(
            select(
                func.count(operation.id).label("operation_count"),
                func.sum(operation.payout_total_kopecks).label(
                    "registered_payouts_kopecks"
                ),
                func.sum(operation.payout_settlement_kopecks).label(
                    "payout_settlement_kopecks"
                ),
                func.sum(operation.payout_advance_kopecks).label(
                    "advance_disbursed_kopecks"
                ),
                func.sum(
                    case((operation.kind == "adjustment", operation.amount_kopecks))
                ).label("adjustments_kopecks"),
                func.sum(
                    case((operation.kind == "opening", operation.amount_kopecks))
                ).label("openings_kopecks"),
                func.sum(
                    case((original.kind == "payout", operation.amount_kopecks))
                ).label("payout_reversals_kopecks"),
                func.sum(
                    case((original.kind == "adjustment", operation.amount_kopecks))
                ).label("adjustment_reversals_kopecks"),
            )
            .select_from(operation)
            .outerjoin(
                original,
                (operation.kind == "reversal")
                & (original.organization_id == operation.organization_id)
                & (original.employee_id == operation.employee_id)
                & (original.id == operation.related_operation_id),
            )
            .where(*conditions)
        )
        .mappings()
        .one()
    )
    return LedgerActivity.model_validate(result)


def _posting_issues(
    session: Session, scope: ReadScope
) -> tuple[list[ReconciliationIssue], int]:
    operation, day, report = FinanceOperation, Workday, WorkdayReportVersion
    conditions = [
        operation.organization_id == scope.organization_id,
        operation.kind.in_(ACCRUAL_KINDS),
    ]
    if scope.employee_id is not None:
        conditions.append(operation.employee_id == scope.employee_id)
    rows = session.execute(
        select(
            operation,
            day.checked_in_at,
            day.ended_at,
            report.state,
            report.snapshot["totals"],
        )
        .outerjoin(day, accrual_scope(operation, day))
        .outerjoin(
            report,
            (report.organization_id == day.organization_id)
            & (report.workday_id == day.id)
            & (report.version == operation.report_version),
        )
        .where(*conditions)
        .order_by(operation.employee_id, operation.sequence)
        .execution_options(yield_per=250)
    )
    totals_by_day: dict[UUID, tuple[int, tuple[int, ...], UUID]] = {}
    issues: list[ReconciliationIssue] = []
    count = 0
    for row, started, ended, state, totals in rows:
        count += 1
        previous = totals_by_day.get(row.workday_id)
        values = tuple(getattr(row, field) for field in REPORT_TO_LEDGER_REWARDS)
        cumulative = (
            tuple(left + right for left, right in zip(previous[1], values, strict=True))
            if previous is not None
            else values
        )
        totals_by_day[row.workday_id] = (row.report_version, cumulative, row.id)
        reference_valid = (
            state == "complete"
            and isinstance(totals, dict)
            and ended is not None
            and row.period_starts_at == started
            and row.period_ends_at == ended
            and row.effective_at == ended
            and (
                row.kind == "accrual"
                if previous is None
                else row.kind == "accrual_delta"
                and row.report_version > previous[0]
                and row.related_operation_id == previous[2]
            )
        )
        if not reference_valid:
            code = "posting_source_invalid"
        elif tuple(
            totals.get(field) for field in REPORT_TO_LEDGER_REWARDS.values()
        ) != cumulative or totals.get("earnings_kopecks") != sum(cumulative):
            code = "posting_differs_from_report"
        else:
            continue
        issues.append(
            ReconciliationIssue(
                code=code,
                employee_id=row.employee_id,
                workday_id=row.workday_id,
                report_version=row.report_version,
                operation_id=row.id,
            )
        )
    return issues, count


def reconcile(
    session: Session, scope: ReadScope, *, offset: int, limit: int
) -> Reconciliation:
    day = Workday
    query, latest, _, status = report_rows_query(scope)
    status_query = query.with_only_columns(
        day.employee_id, day.id, latest.version, status.label("status")
    )
    statuses = status_query.subquery()
    counts = dict(
        session.execute(
            select(statuses.c.status, func.count()).group_by(statuses.c.status)
        ).all()
    )
    issues, checked_postings = _posting_issues(session, scope)
    for employee_id, workday_id, version, _ in session.execute(
        status_query.where(status == "accrual_pending")
    ):
        issues.append(
            ReconciliationIssue(
                code="missing_accrual",
                employee_id=employee_id,
                workday_id=workday_id,
                report_version=version,
            )
        )
    for row in pending_violation_reversals(
        session, organization_id=scope.organization_id, employee_id=scope.employee_id
    ):
        issues.append(
            ReconciliationIssue(
                code="violation_reversal_required",
                employee_id=row.employee_id,
                workday_id=row.workday_id,
                operation_id=row.id,
            )
        )

    employees = _scoped_employees(scope.organization_id, scope.employee_id, None)
    count = session.scalar(select(func.count()).select_from(employees.subquery()))
    invalid: set[UUID] = set()
    balances = _balances(
        session, scope.organization_id, employees, invalid_accounts=invalid
    )
    issues.extend(
        ReconciliationIssue(code="invalid_balance_projection", employee_id=employee_id)
        for employee_id in invalid
    )
    operation = FinanceOperation
    journal_sums = session.execute(
        select(operation.employee_id, func.sum(operation.amount_kopecks))
        .where(
            operation.organization_id == scope.organization_id,
            operation.employee_id.in_(employees),
        )
        .group_by(operation.employee_id)
    )
    for employee_id, signed in journal_sums:
        if employee_id in invalid:
            continue
        balance = balances[employee_id]
        if (
            signed != balance.balance_kopecks
            or signed
            != balance.due_kopecks
            - balance.advance_kopecks
            - balance.overpayment_kopecks
            - balance.unreconciled_debit_kopecks
        ):
            issues.append(
                ReconciliationIssue(
                    code="balance_differs_from_journal", employee_id=employee_id
                )
            )
    issues.sort(
        key=lambda issue: (
            issue.employee_id,
            str(issue.workday_id),
            issue.report_version or 0,
            issue.code,
            str(issue.operation_id),
        )
    )
    return Reconciliation(
        offset=offset,
        limit=limit,
        next_offset=offset + limit if len(issues) > offset + limit else None,
        items=issues[offset : offset + limit],
        total_issues=len(issues),
        legacy_unposted=counts.get("legacy_unposted", 0),
        review_required=counts.get("review_required", 0),
        not_confirmed=counts.get("not_confirmed", 0),
        checked_postings=checked_postings,
        checked_accounts=count,
        current_balances=None if invalid else _balance_totals(balances, count),
    )
