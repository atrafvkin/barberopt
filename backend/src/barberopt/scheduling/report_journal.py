"""Filter workday history through the common organization and employee scope."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from barberopt.auth.models import Account
from barberopt.errors import APIError
from barberopt.scheduling.report_models import WorkdayReportVersion
from barberopt.scheduling.report_schemas import ReportTotals, WorkdayJournalItem
from barberopt.scheduling.report_service import correction_views
from barberopt.scheduling.workday_access import workday_scope
from barberopt.scheduling.workday_models import Workday, WorkdayViolation


@dataclass(frozen=True, slots=True)
class JournalFilters:
    branch_id: UUID | None
    employee_id: UUID | None
    since: datetime | None
    until: datetime | None
    workday_state: str | None
    lateness: str | None
    badge: bool | None
    report_state: str | None
    discrepancies: bool | None


def journal(
    session: Session,
    account: Account,
    filters: JournalFilters,
    *,
    offset: int,
    limit: int,
) -> list[WorkdayJournalItem]:
    if filters.since and filters.until and filters.since >= filters.until:
        raise APIError(422, "workday_invalid_period", "укажите непустой период")
    day, report, violation = Workday, WorkdayReportVersion, WorkdayViolation
    newest = (
        select(func.max(report.version))
        .where(
            report.organization_id == day.organization_id, report.workday_id == day.id
        )
        .correlate(day)
        .scalar_subquery()
    )
    # Every filter still uses the shared organization, branch and master scope.
    query = (
        select(day, report, violation)
        .outerjoin(
            report,
            (report.organization_id == day.organization_id)
            & (report.workday_id == day.id)
            & (report.version == newest),
        )
        .outerjoin(
            violation,
            (violation.organization_id == day.organization_id)
            & (violation.workday_id == day.id)
            & (violation.kind == "late"),
        )
        .where(*workday_scope(account))
    )
    discrepancy = or_(
        report.state == "review_required",
        report.snapshot["stock_reconciliation_required"].as_boolean().is_(True),
    )
    if filters.branch_id is not None:
        query = query.where(day.branch_id == filters.branch_id)
    if filters.employee_id is not None:
        query = query.where(day.employee_id == filters.employee_id)
    if filters.since is not None:
        query = query.where(day.checked_in_at >= filters.since)
    if filters.until is not None:
        query = query.where(day.checked_in_at < filters.until)
    if filters.workday_state is not None:
        query = query.where(
            day.ended_at.is_(None)
            if filters.workday_state == "active"
            else day.ended_at.is_not(None)
        )
    if filters.lateness is not None:
        condition = {
            "none": violation.id.is_(None),
            "pending": violation.id.is_not(None)
            & violation.confirmed_at.is_(None)
            & violation.cancelled_at.is_(None),
            "confirmed": violation.confirmed_at.is_not(None)
            & violation.cancelled_at.is_(None),
            "cancelled": violation.cancelled_at.is_not(None),
        }[filters.lateness]
        query = query.where(condition)
    if filters.badge is not None:
        query = query.where(
            day.badge_confirmed_at.is_not(None)
            if filters.badge
            else day.badge_confirmed_at.is_(None)
        )
    if filters.report_state is not None:
        query = query.where(
            report.state.is_(None)
            if filters.report_state == "draft"
            else report.state == filters.report_state
        )
    if filters.discrepancies is not None:
        query = query.where(
            discrepancy.is_(filters.discrepancies)
            if filters.discrepancies
            else discrepancy.is_not(True)
        )

    result = []
    for row, stored, late in session.execute(
        query.order_by(day.checked_in_at.desc(), day.id).offset(offset).limit(limit)
    ):
        result.append(
            WorkdayJournalItem(
                id=row.id,
                branch_id=row.branch_id,
                employee_id=row.employee_id,
                timezone=row.timezone,
                checked_in_at=row.checked_in_at,
                ended_at=row.ended_at,
                planned_starts_at=row.planned_starts_at,
                planned_ends_at=row.planned_ends_at,
                badge_confirmed_at=row.badge_confirmed_at,
                report_state=stored.state if stored is not None else "draft",
                report_version=stored.version if stored is not None else None,
                lateness_state=(
                    "none"
                    if late is None
                    else "cancelled"
                    if late.cancelled_at is not None
                    else "confirmed"
                    if late.confirmed_at is not None
                    else "pending"
                ),
                late_seconds=late.late_seconds if late is not None else None,
                has_discrepancies=stored is not None
                and (
                    stored.state == "review_required"
                    or stored.snapshot["stock_reconciliation_required"]
                ),
                corrections=correction_views(session, row),
                totals=ReportTotals.model_validate(stored.snapshot["totals"])
                if stored is not None
                else None,
            )
        )
    return result
