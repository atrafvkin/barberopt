"""Append exact amounts from immutable, confirmed workday reports to the journal."""

from dataclasses import asdict, dataclass
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, Role
from barberopt.errors import APIError
from barberopt.finance.ledger import append_operation
from barberopt.finance.models import MAX_FINANCE_AMOUNT, FinanceOperation
from barberopt.inventory.access import lock_inventory
from barberopt.scheduling.report_models import WorkdayReportVersion
from barberopt.scheduling.report_schemas import ReportWindow
from barberopt.scheduling.workday_access import get_workday
from barberopt.scheduling.workday_models import Workday

ACCRUAL_KINDS = ("accrual", "accrual_delta")


@dataclass(frozen=True, slots=True)
class Components:
    ordinary_reward_kopecks: int
    camouflage_reward_kopecks: int
    sale_reward_kopecks: int
    tips_kopecks: int

    @property
    def total(self) -> int:
        return (
            self.ordinary_reward_kopecks
            + self.camouflage_reward_kopecks
            + self.sale_reward_kopecks
            + self.tips_kopecks
        )

    def minus(self, earlier: "Components") -> "Components":
        return Components(
            ordinary_reward_kopecks=self.ordinary_reward_kopecks
            - earlier.ordinary_reward_kopecks,
            camouflage_reward_kopecks=self.camouflage_reward_kopecks
            - earlier.camouflage_reward_kopecks,
            sale_reward_kopecks=self.sale_reward_kopecks - earlier.sale_reward_kopecks,
            tips_kopecks=self.tips_kopecks - earlier.tips_kopecks,
        )


def _components(report: WorkdayReportVersion) -> Components:
    totals = report.snapshot["totals"]
    values = Components(
        ordinary_reward_kopecks=totals["ordinary_reward_kopecks"],
        camouflage_reward_kopecks=totals["camouflage_reward_kopecks"],
        sale_reward_kopecks=totals["sales_reward_kopecks"],
        tips_kopecks=totals["tips_kopecks"],
    )
    if (
        report.state != "complete"
        or any(
            type(amount) is not int or amount < 0 for amount in asdict(values).values()
        )
        or type(totals["earnings_kopecks"]) is not int
        or values.total != totals["earnings_kopecks"]
    ):
        raise APIError(
            409,
            "finance_report_amount_incomplete",
            "для начисления нужен полный подтверждённый расчёт",
        )
    if values.total > MAX_FINANCE_AMOUNT:
        raise APIError(
            422,
            "finance_report_amount_out_of_range",
            "сумма подтверждённого заработка выходит за пределы журнала",
        )
    return values


def _workday_entries(day: Workday):
    row = FinanceOperation
    return select(row).where(
        row.organization_id == day.organization_id,
        row.employee_id == day.employee_id,
        row.workday_id == day.id,
        row.kind.in_(ACCRUAL_KINDS),
    )


def _latest_entry(session: Session, day: Workday) -> FinanceOperation | None:
    return session.scalar(
        _workday_entries(day).order_by(FinanceOperation.report_version.desc()).limit(1)
    )


def _posted_entry(
    session: Session, day: Workday, report: WorkdayReportVersion
) -> FinanceOperation | None:
    return session.scalar(
        _workday_entries(day).where(FinanceOperation.report_version == report.version)
    )


def is_enrolled(
    session: Session, day: Workday, previous: WorkdayReportVersion | None
) -> bool:
    # Old reports on 0012 have no marker. Backfill enrolls the workday through the journal.
    return (
        previous is None
        or previous.snapshot.get("finance_enrolled") is True
        or _latest_entry(session, day) is not None
    )


def _post(
    session: Session,
    actor: Account,
    day: Workday,
    report: WorkdayReportVersion,
    *,
    inclusion_reason: str | None = None,
) -> FinanceOperation:
    amounts = _components(report)
    previous = _latest_entry(session, day)
    kind = "accrual"
    if previous is not None:
        if previous.report_version >= report.version:
            raise APIError(
                409,
                "finance_report_version_changed",
                "загрузите актуальную версию отчёта",
            )
        earlier = session.scalar(
            select(WorkdayReportVersion).where(
                WorkdayReportVersion.organization_id == day.organization_id,
                WorkdayReportVersion.workday_id == day.id,
                WorkdayReportVersion.version == previous.report_version,
            )
        )
        amounts = amounts.minus(_components(earlier))
        kind = "accrual_delta"

    window = ReportWindow.model_validate(report.snapshot["window"])
    if (window.workday_id, window.branch_id, window.employee_id) != (
        day.id,
        day.branch_id,
        day.employee_id,
    ) or (window.begins_at, window.ends_at) != (day.checked_in_at, day.ended_at):
        raise APIError(
            409, "finance_report_scope_mismatch", "период отчёта требует сверки"
        )
    key = f"report:{report.id}"
    return append_operation(
        session,
        organization_id=day.organization_id,
        employee_id=day.employee_id,
        kind=kind,
        amount_kopecks=amounts.total,
        effective_at=window.ends_at,
        actor_account_id=actor.id,
        idempotency_key=key,
        request_digest=sha256(key.encode()).hexdigest(),
        branch_id=day.branch_id,
        workday_id=day.id,
        report_version=report.version,
        related_operation_id=previous.id if previous is not None else None,
        period_starts_at=window.begins_at,
        period_ends_at=window.ends_at,
        reason=inclusion_reason
        if inclusion_reason is not None
        else report.revision_reason,
        **asdict(amounts),
    )


def accrue_confirmed_report(
    session: Session, actor: Account, day: Workday, report: WorkdayReportVersion
) -> FinanceOperation | None:
    """The report writer already holds the organization lock in this transaction."""
    if (
        report.state != "complete"
        or report.snapshot.get("finance_enrolled") is not True
    ):
        return None
    return _posted_entry(session, day, report) or _post(session, actor, day, report)


def include_previous_report(
    session: Session, actor: Account, report_id: UUID, reason: str
) -> tuple[FinanceOperation, bool]:
    """Explicitly enroll one current and complete historical report."""
    if actor.role != Role.OWNER:
        raise APIError(403, "finance_forbidden", "требуются полномочия владельца")
    lock_inventory(session, actor.organization_id)
    table = WorkdayReportVersion
    report = session.scalar(
        select(table).where(
            table.organization_id == actor.organization_id, table.id == report_id
        )
    )
    if report is None:
        raise APIError(404, "finance_report_unavailable", "отчёт недоступен")
    day = get_workday(session, actor, report.workday_id)
    existing = _posted_entry(session, day, report)
    if existing is not None:
        return existing, False
    latest_version = session.scalar(
        select(table.version)
        .where(table.organization_id == day.organization_id, table.workday_id == day.id)
        .order_by(table.version.desc())
        .limit(1)
    )
    if latest_version != report.version:
        raise APIError(
            409, "finance_report_version_changed", "загрузите актуальную версию отчёта"
        )
    return _post(session, actor, day, report, inclusion_reason=reason), True
