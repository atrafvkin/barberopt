"""Read immutable report facts on the original workday's local calendar."""

from calendar import monthrange
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, or_, select, true
from sqlalchemy.orm import Session, aliased, load_only

from barberopt.errors import APIError
from barberopt.finance.models import FinanceOperation
from barberopt.finance.read_schemas import (
    BranchEarnings,
    EarningsReport,
    EarningsSummary,
    FinanceReportStatus,
    ReadPeriod,
    ReportAmounts,
    ReportStatusFilter,
    RewardBreakdown,
    ShiftEarnings,
    TimeFilter,
    VisitMetrics,
)
from barberopt.organizations.models import Branch
from barberopt.scheduling.report_earnings import calculate_earnings
from barberopt.scheduling.report_models import WorkdayReportVersion
from barberopt.scheduling.report_schemas import ServiceCategory, WorkdayReportSnapshot
from barberopt.scheduling.workday_models import Workday

ACCRUAL_KINDS = ("accrual", "accrual_delta")
REPORT_STATUSES: tuple[FinanceReportStatus, ...] = (
    "not_confirmed",
    "review_required",
    "legacy_unposted",
    "accrual_pending",
    "posted",
)
REPORT_TO_LEDGER_REWARDS = {
    "ordinary_reward_kopecks": "ordinary_reward_kopecks",
    "camouflage_reward_kopecks": "camouflage_reward_kopecks",
    "sale_reward_kopecks": "sales_reward_kopecks",
    "tips_kopecks": "tips_kopecks",
}


def resolve_period(
    filters: TimeFilter, timezone: str, *, now: datetime | None = None
) -> ReadPeriod:
    tz = ZoneInfo(timezone)
    today = (now or datetime.now(UTC)).astimezone(tz).date()
    error = APIError(422, "finance_invalid_period", "проверьте границы периода")
    if any(
        value is not None and not date(2, 1, 1) <= value <= date(9998, 12, 31)
        for value in (filters.anchor_date, filters.start_date, filters.end_date)
    ):
        raise error
    if filters.period == "custom":
        start, end = filters.start_date, filters.end_date
        if (
            filters.anchor_date is not None
            or start is None
            or end is None
            or start > end
        ):
            raise error
    else:
        if filters.start_date is not None or filters.end_date is not None:
            raise error
        anchor = filters.anchor_date or today
        if filters.period == "day":
            start = end = anchor
        elif filters.period == "week":
            start = anchor - timedelta(days=anchor.weekday())
            end = start + timedelta(days=6)
        else:
            start = anchor.replace(day=1)
            end = anchor.replace(day=monthrange(anchor.year, anchor.month)[1])
    return ReadPeriod(
        kind=filters.period,
        timezone=timezone,
        start_date=start,
        end_date=end,
        starts_at=datetime.combine(start, time.min, tz).astimezone(UTC),
        ends_before=datetime.combine(end + timedelta(days=1), time.min, tz).astimezone(
            UTC
        ),
    )


@dataclass(frozen=True, slots=True)
class ReadScope:
    organization_id: UUID
    timezone: str
    employee_id: UUID | None = None
    branch_id: UUID | None = None
    period: ReadPeriod | None = None
    category: ServiceCategory | None = None
    report_status: ReportStatusFilter | None = None


def accrual_scope(operation, day):
    return (
        (operation.organization_id == day.organization_id)
        & (operation.employee_id == day.employee_id)
        & (operation.branch_id == day.branch_id)
        & (operation.workday_id == day.id)
        & operation.kind.in_(ACCRUAL_KINDS)
    )


def report_rows_query(scope: ReadScope):
    day, entry = Workday, FinanceOperation
    latest = aliased(WorkdayReportVersion, name="latest_report")
    booked = aliased(WorkdayReportVersion, name="booked_report")
    newest = (
        select(func.max(WorkdayReportVersion.version))
        .where(
            WorkdayReportVersion.organization_id == day.organization_id,
            WorkdayReportVersion.workday_id == day.id,
        )
        .correlate(day)
        .scalar_subquery()
    )
    posted = (
        select(
            func.max(entry.report_version).label("version"),
            func.sum(entry.amount_kopecks).label("amount_kopecks"),
            *(
                func.sum(getattr(entry, field)).label(field)
                for field in REPORT_TO_LEDGER_REWARDS
            ),
        )
        .where(accrual_scope(entry, day))
        .correlate(day)
        .lateral("posted")
    )
    status = case(
        (latest.id.is_(None), "not_confirmed"),
        (latest.state == "review_required", "review_required"),
        (latest.version == booked.version, "posted"),
        (
            latest.snapshot["finance_enrolled"].as_boolean().is_not(True)
            & booked.id.is_(None),
            "legacy_unposted",
        ),
        else_="accrual_pending",
    )
    query = (
        select(day, Branch.name, latest, booked, posted, status.label("report_status"))
        .join(
            Branch,
            (Branch.organization_id == day.organization_id)
            & (Branch.id == day.branch_id),
        )
        .outerjoin(
            latest,
            (latest.organization_id == day.organization_id)
            & (latest.workday_id == day.id)
            & (latest.version == newest),
        )
        .outerjoin(posted, true())
        .outerjoin(
            booked,
            (booked.organization_id == day.organization_id)
            & (booked.workday_id == day.id)
            & (booked.version == posted.c.version),
        )
        .where(day.organization_id == scope.organization_id)
    )
    if scope.employee_id is not None:
        query = query.where(day.employee_id == scope.employee_id)
    if scope.branch_id is not None:
        query = query.where(day.branch_id == scope.branch_id)
    if scope.period is not None:
        query = query.where(
            day.checked_in_at >= scope.period.starts_at,
            day.checked_in_at < scope.period.ends_before,
        )
    if scope.report_status is not None:
        query = query.where(
            latest.state == "complete"
            if scope.report_status == "complete"
            else status == scope.report_status
        )
    if scope.category is not None:
        query = query.where(
            or_(
                latest.id.is_(None),
                latest.state == "review_required",
                latest.snapshot["totals"]["service_quantity_by_category"][
                    scope.category
                ].as_integer()
                > 0,
                booked.snapshot["totals"]["service_quantity_by_category"][
                    scope.category
                ].as_integer()
                > 0,
            )
        )
    return query, latest, booked, status


@dataclass(frozen=True, slots=True)
class ServiceLine:
    occurrence_id: UUID
    category: ServiceCategory
    quantity: int
    gross_kopecks: int | None
    client_id: UUID | None
    source_backed: bool


def service_lines(snapshot: WorkdayReportSnapshot) -> Iterator[ServiceLine]:
    for service in snapshot.services:
        yield ServiceLine(
            service.matched_line_id or service.occurrence_id,
            service.category,
            service.quantity,
            service.gross_kopecks,
            service.client_id,
            service.origin == "dikidi" or service.matched_line_id is not None,
        )
    for camouflage in snapshot.camouflages:
        yield ServiceLine(
            camouflage.source_line_id or camouflage.procedure.occurrence_id,
            "camouflage",
            1,
            camouflage.report_reward.service_price_kopecks,
            camouflage.client_id,
            camouflage.source_line_id is not None,
        )


def _report_amounts(
    snapshot: WorkdayReportSnapshot, category: ServiceCategory | None
) -> tuple[ReportAmounts, int | None]:
    totals = snapshot.totals
    if category is None:
        return ReportAmounts(
            services_kopecks=totals.services_kopecks,
            sales_kopecks=totals.sales_kopecks,
            earnings_kopecks=totals.earnings_kopecks,
            barbershop_share_before_expenses_kopecks=totals.barbershop_share_before_expenses_kopecks,
            **{
                output_name: getattr(totals, report_name)
                for output_name, report_name in REPORT_TO_LEDGER_REWARDS.items()
            },
        ), totals.known_earnings_kopecks

    # Use the report's saved rate and the same rounding path for selected ordinary
    # lines. Camouflage reuses each saved per-procedure reward.
    selected = calculate_earnings(
        [line for line in snapshot.services if line.category == category],
        snapshot.camouflages if category == "camouflage" else [],
        [],
        rule=snapshot.rule,
        tips=None,
        services_complete=snapshot.services_complete,
        sales_complete=True,
    )
    ordinary = (
        (
            totals.ordinary_reward_kopecks
            if totals.ordinary_reward_kopecks is not None
            else selected.ordinary_reward_kopecks
        )
        if category == "haircut"
        else None
    )
    camouflage = totals.camouflage_reward_kopecks if category == "camouflage" else None
    reward = ordinary if category == "haircut" else camouflage
    gross = selected.services_kopecks
    return ReportAmounts(
        services_kopecks=gross,
        ordinary_reward_kopecks=ordinary,
        camouflage_reward_kopecks=camouflage,
        earnings_kopecks=reward,
        barbershop_share_before_expenses_kopecks=(
            gross - reward if gross is not None and reward is not None else None
        ),
    ), selected.known_earnings_kopecks if category in {
        "haircut",
        "camouflage",
    } else None


def report_view(
    report: WorkdayReportVersion,
    snapshot: WorkdayReportSnapshot,
    category: ServiceCategory | None,
) -> EarningsReport:
    amounts, known = _report_amounts(snapshot, category)
    return EarningsReport(
        report_id=report.id,
        version=report.version,
        confirmed_at=report.created_at,
        amounts=amounts,
        known_earnings_kopecks=known,
        review_reasons=snapshot.review_reasons,
    )


@dataclass(frozen=True, slots=True)
class ReportRead:
    view: ShiftEarnings
    latest_snapshot: WorkdayReportSnapshot | None
    confirmed_snapshot: WorkdayReportSnapshot | None


def _reward_breakdown(
    values: tuple, category: ServiceCategory | None
) -> RewardBreakdown:
    return RewardBreakdown(
        **{
            field: int(value)
            for field, value in zip(REPORT_TO_LEDGER_REWARDS, values, strict=True)
            if value is not None
            and (
                category is None
                or (category == "haircut" and field == "ordinary_reward_kopecks")
                or (category == "camouflage" and field == "camouflage_reward_kopecks")
            )
        }
    )


def report_reads(
    session: Session,
    scope: ReadScope,
    *,
    workday_id: UUID | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> Iterator[ReportRead]:
    query, latest, booked, _ = report_rows_query(scope)
    query = query.options(
        *(
            load_only(
                row.id,
                row.version,
                row.created_at,
                row.state,
                row.snapshot,
                raiseload=True,
            )
            for row in (latest, booked)
        )
    )
    if workday_id is not None:
        query = query.where(Workday.id == workday_id)
    query = (
        query.order_by(Workday.checked_in_at.desc(), Workday.id)
        .offset(offset)
        .limit(limit)
    )
    if limit is None:
        query = query.execution_options(yield_per=250)
    for (
        day,
        branch_name,
        last,
        paid,
        paid_version,
        paid_total,
        *fields,
    ) in session.execute(query):
        latest_snapshot = (
            WorkdayReportSnapshot.model_validate(last.snapshot) if last else None
        )
        if last is not None and last.state == "complete":
            confirmed, confirmed_snapshot = last, latest_snapshot
        elif paid is not None and paid.state == "complete":
            confirmed, confirmed_snapshot = (
                paid,
                WorkdayReportSnapshot.model_validate(paid.snapshot),
            )
        else:
            confirmed = confirmed_snapshot = None
        paid_rewards = (
            _reward_breakdown(tuple(fields[:-1]), scope.category)
            if paid_version is not None
            else None
        )
        paid_amount = int(paid_total) if paid_total is not None else None
        if scope.category is not None and paid_rewards is not None:
            paid_amount = (
                paid_rewards.ordinary_reward_kopecks
                if scope.category == "haircut"
                else paid_rewards.camouflage_reward_kopecks
                if scope.category == "camouflage"
                else None
            )
        yield ReportRead(
            view=ShiftEarnings(
                workday_id=day.id,
                employee_id=day.employee_id,
                branch_id=day.branch_id,
                branch_name=branch_name,
                local_work_date=day.checked_in_at.astimezone(
                    ZoneInfo(scope.timezone)
                ).date(),
                checked_in_at=day.checked_in_at,
                ended_at=day.ended_at,
                category=scope.category,
                status=fields[-1],
                latest_report_state=last.state if last else None,
                latest_report_version=last.version if last else None,
                confirmed=report_view(confirmed, confirmed_snapshot, scope.category)
                if confirmed_snapshot is not None
                else None,
                preliminary=(
                    report_view(last, latest_snapshot, scope.category)
                    if last is not None and last.state == "review_required"
                    else None
                ),
                posted_report_id=paid.id if paid is not None else None,
                posted_report_version=paid_version,
                posted_earnings_kopecks=paid_amount,
                posted_rewards=paid_rewards,
            ),
            latest_snapshot=latest_snapshot,
            confirmed_snapshot=confirmed_snapshot,
        )


def _add_amounts(target: Counter, amounts: ReportAmounts | RewardBreakdown) -> None:
    for field, amount in amounts.model_dump(exclude_none=True).items():
        target[field] += amount


type VisitKey = tuple[UUID | None, UUID]


def _visit_key(
    workday_id: UUID, client_id: UUID, source_clients: set[UUID]
) -> VisitKey:
    return (None if client_id in source_clients else workday_id, client_id)


def _source_clients(lines: list[ServiceLine]) -> set[UUID]:
    return {
        line.client_id
        for line in lines
        if line.source_backed and line.client_id is not None
    }


class EarningsAccumulator:
    def __init__(self) -> None:
        self.status_counts: Counter[FinanceReportStatus] = Counter()
        self.confirmed_count = self.posted_count = self.known_services_without_price = 0
        self.services_without_visit = 0
        self.priced_visits: dict[VisitKey, dict[UUID, int]] = defaultdict(dict)
        self.unpriced_visits: set[VisitKey] = set()
        self.observed_unpriced_visits: set[VisitKey] = set()
        self.confirmed_amounts: Counter[str] = Counter()
        self.posted_rewards: Counter[str] = Counter()
        self.additive: Counter[str] = Counter()

    def add(self, row: ReportRead) -> None:
        view = row.view
        self.status_counts[view.status] += 1
        if view.posted_report_version is not None:
            self.posted_count += 1
            _add_amounts(self.posted_rewards, view.posted_rewards)
        if view.posted_earnings_kopecks is not None:
            self.additive["posted"] += view.posted_earnings_kopecks
        if (
            view.preliminary is not None
            and view.preliminary.known_earnings_kopecks is not None
        ):
            self.additive["preliminary"] += view.preliminary.known_earnings_kopecks
        if row.latest_snapshot is not None:
            lines = list(service_lines(row.latest_snapshot))
            source_clients = _source_clients(lines)
            for line in lines:
                if view.category is not None and line.category != view.category:
                    continue
                if line.client_id is None:
                    self.services_without_visit += line.quantity
                if line.gross_kopecks is None:
                    self.known_services_without_price += line.quantity
                    if line.client_id is not None:
                        self.observed_unpriced_visits.add(
                            _visit_key(view.workday_id, line.client_id, source_clients)
                        )

        snapshot = row.confirmed_snapshot
        if snapshot is None or view.confirmed is None:
            return
        self.confirmed_count += 1
        _add_amounts(self.confirmed_amounts, view.confirmed.amounts)
        lines = list(service_lines(snapshot))
        source_clients = _source_clients(lines)
        selected = [
            line
            for line in lines
            if view.category is None or line.category == view.category
        ]
        if snapshot.services_complete:
            self.additive["service_quantity"] += sum(line.quantity for line in selected)
        for line in selected:
            if line.client_id is None:
                continue
            key = _visit_key(view.workday_id, line.client_id, source_clients)
            if line.gross_kopecks is None:
                self.unpriced_visits.add(key)
            else:
                lines_by_id = self.priced_visits[key]
                agreed = lines_by_id.setdefault(line.occurrence_id, line.gross_kopecks)
                if agreed != line.gross_kopecks:
                    self.unpriced_visits.add(key)

    def summary(self) -> EarningsSummary:
        priced = {
            key: sum(amounts.values())
            for key, amounts in self.priced_visits.items()
            if key not in self.unpriced_visits
        }
        known_visit_count = len(self.priced_visits.keys() | self.unpriced_visits)
        complete = bool(self.confirmed_count) and not (
            self.status_counts["not_confirmed"] or self.status_counts["review_required"]
        )
        priced_total = sum(priced.values()) if priced else None
        return EarningsSummary(
            status_counts={
                status: self.status_counts[status] for status in REPORT_STATUSES
            },
            confirmed_report_count=self.confirmed_count,
            posted_workday_count=self.posted_count,
            confirmed_amounts=ReportAmounts(**self.confirmed_amounts),
            confirmed_service_quantity=self.additive.get("service_quantity"),
            known_services_without_price=self.known_services_without_price,
            visits=VisitMetrics(
                known_visits=known_visit_count,
                services_without_visit=self.services_without_visit,
                known_visits_with_unknown_prices=len(
                    self.unpriced_visits | self.observed_unpriced_visits
                ),
                priced_visits=len(priced),
                priced_visit_services_kopecks=priced_total,
                average_service_check_kopecks=(
                    (priced_total + len(priced) // 2) // len(priced)
                    if priced_total is not None
                    else None
                ),
                complete=complete
                and not (
                    self.services_without_visit
                    or self.unpriced_visits
                    or self.observed_unpriced_visits
                ),
            ),
            confirmed_amounts_complete=complete,
            posted_earnings_kopecks=self.additive.get("posted"),
            posted_rewards=RewardBreakdown(**self.posted_rewards)
            if self.posted_count
            else None,
            preliminary_known_earnings_kopecks=self.additive.get("preliminary"),
        )


def earnings_summary(
    session: Session, scope: ReadScope
) -> tuple[EarningsSummary, list[BranchEarnings]]:
    aggregate = EarningsAccumulator()
    branches: dict[tuple[UUID, str], EarningsAccumulator] = {}
    for row in report_reads(session, scope):
        aggregate.add(row)
        key = row.view.branch_id, row.view.branch_name
        if key not in branches:
            branches[key] = EarningsAccumulator()
        branches[key].add(row)
    return aggregate.summary(), [
        BranchEarnings(branch_id=branch_id, branch_name=name, summary=branch.summary())
        for (branch_id, name), branch in sorted(
            branches.items(), key=lambda item: (item[0][1].casefold(), item[0][0])
        )
    ]
