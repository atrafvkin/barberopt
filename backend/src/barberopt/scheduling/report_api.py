from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import AwareDatetime
from sqlalchemy import select

from barberopt.auth.dependencies import CurrentAccount
from barberopt.db import DatabaseSession
from barberopt.inventory.access import lock_inventory
from barberopt.inventory.operations_api import Limit, Offset, mutation_header
from barberopt.scheduling.report_dikidi import request_report_refresh
from barberopt.scheduling.report_journal import JournalFilters, journal
from barberopt.scheduling.report_models import WorkdayReportRule
from barberopt.scheduling.report_rules import publish_rule, read_rule, rule_view
from barberopt.scheduling.report_schemas import (
    ReportConfirmation,
    ReportEdit,
    ReportPreview,
    ReportRefresh,
    ReportRuleView,
    ReportVersionView,
    ReportView,
    RuleRates,
    WorkdayJournalItem,
)
from barberopt.scheduling.report_service import (
    confirm_report,
    get_report,
    preview_report,
    report_history,
)
from barberopt.scheduling.workday_access import get_workday

router = APIRouter(tags=["отчёт рабочего дня"])


@router.get("/workdays", summary="журнал рабочих смен")
def workdays(
    account: CurrentAccount,
    session: DatabaseSession,
    branch_id: UUID | None = None,
    employee_id: UUID | None = None,
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
    workday_state: Literal["active", "ended"] | None = None,
    lateness: Literal["none", "pending", "confirmed", "cancelled"] | None = None,
    badge: Annotated[bool | None, Query(description="подтверждение бейджа")] = None,
    report_state: Literal["draft", "complete", "review_required"] | None = None,
    discrepancies: bool | None = None,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[WorkdayJournalItem]:
    return journal(
        session,
        account,
        JournalFilters(
            branch_id,
            employee_id,
            since,
            until,
            workday_state,
            lateness,
            badge,
            report_state,
            discrepancies,
        ),
        offset=offset,
        limit=limit,
    )


@router.get(
    "/workdays/{workday_id}/report", summary="предложение или сохранённый отчёт"
)
def report(
    workday_id: UUID, account: CurrentAccount, session: DatabaseSession
) -> ReportView:
    return get_report(session, account, workday_id)


@router.get("/workdays/{workday_id}/report/versions", summary="история версий отчёта")
def versions(
    workday_id: UUID,
    account: CurrentAccount,
    session: DatabaseSession,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[ReportVersionView]:
    return report_history(session, account, workday_id, offset=offset, limit=limit)


@router.post(
    "/workdays/{workday_id}/report/preview",
    summary="предпросмотр с фактическими уточнениями",
    openapi_extra=mutation_header,
)
def preview(
    workday_id: UUID,
    edit: ReportEdit,
    account: CurrentAccount,
    session: DatabaseSession,
) -> ReportPreview:
    return preview_report(session, account, workday_id, edit)


@router.post(
    "/workdays/{workday_id}/report/confirm",
    summary="подтвердить фактические данные и сохранить версию отчёта",
    description="для уточнения сохранённой версии передайте base_version и причину в том же запросе",
    openapi_extra=mutation_header,
)
def confirm(
    workday_id: UUID,
    command: ReportConfirmation,
    account: CurrentAccount,
    session: DatabaseSession,
) -> ReportVersionView:
    result = confirm_report(session, account, workday_id, command)
    session.commit()
    return result


@router.post(
    "/workdays/{workday_id}/report/refresh",
    summary="обновить данные отчёта через существующую очередь DIKIDI",
    openapi_extra=mutation_header,
)
def refresh(
    workday_id: UUID, account: CurrentAccount, session: DatabaseSession
) -> ReportRefresh:
    lock_inventory(session, account.organization_id)
    day = get_workday(session, account, workday_id)
    result = request_report_refresh(session, day)
    session.commit()
    return result


@router.get("/workday-report-rules", summary="версии ставок отчёта")
def report_rules(
    account: CurrentAccount,
    session: DatabaseSession,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[ReportRuleView]:
    table = WorkdayReportRule
    rows = session.scalars(
        select(table)
        .where(table.organization_id == account.organization_id)
        .order_by(table.version.desc())
        .offset(offset)
        .limit(limit)
    ).all()
    if not rows and offset == 0:
        return [rule_view(read_rule(session, account, datetime.now(UTC)))]
    return [rule_view(row) for row in rows]


@router.post(
    "/workday-report-rules",
    summary="опубликовать новые ставки для будущих отчётов",
    openapi_extra=mutation_header,
)
def save_rule(
    request: RuleRates, account: CurrentAccount, session: DatabaseSession
) -> ReportRuleView:
    result = publish_rule(session, account, request)
    session.commit()
    return result
