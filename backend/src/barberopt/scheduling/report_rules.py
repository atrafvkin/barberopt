"""Exact per-line workday rates with a persistent historical version."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, Role
from barberopt.errors import APIError
from barberopt.inventory.access import lock_inventory
from barberopt.organizations.models import Organization
from barberopt.scheduling.report_models import WorkdayReportRule
from barberopt.scheduling.report_schemas import ReportRuleView, RuleRates


def rule_view(row: WorkdayReportRule) -> ReportRuleView:
    return ReportRuleView.model_validate(row, from_attributes=True)


def read_rule(session: Session, account: Account, at: datetime) -> WorkdayReportRule:
    row = WorkdayReportRule
    rule = session.scalar(
        select(row)
        .where(row.organization_id == account.organization_id, row.effective_at <= at)
        .order_by(row.version.desc())
        .limit(1)
    )
    if rule is not None:
        return rule
    org = session.get(Organization, account.organization_id)
    return WorkdayReportRule(
        organization_id=org.id,
        version=1,
        effective_at=org.created_at,
        published_by_account_id=None,
        haircut_rate_bps=4_500,
        sale_rate_bps=1_000,
    )


def store_rule(session: Session, rule: WorkdayReportRule) -> None:
    if rule not in session:
        session.add(rule)
        session.flush()


def publish_rule(
    session: Session, account: Account, request: RuleRates
) -> ReportRuleView:
    if account.role != Role.OWNER:
        raise APIError(403, "workday_rules_forbidden", "требуются полномочия владельца")
    lock_inventory(session, account.organization_id)
    now = datetime.now(UTC)
    active = read_rule(session, account, now)
    store_rule(session, active)
    if (
        active.haircut_rate_bps == request.haircut_rate_bps
        and active.sale_rate_bps == request.sale_rate_bps
    ):
        return rule_view(active)
    next_rule = WorkdayReportRule(
        organization_id=account.organization_id,
        version=active.version + 1,
        effective_at=now,
        published_by_account_id=account.id,
        **request.model_dump(),
    )
    store_rule(session, next_rule)
    return rule_view(next_rule)


def calculate_percentage(amount: int, rate_bps: int) -> int:
    return (amount * rate_bps + 5_000) // 10_000
