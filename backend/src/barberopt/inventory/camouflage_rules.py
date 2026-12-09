"""Versioned stock norms and pure integer reward estimates."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, Role
from barberopt.errors import APIError, unauthorized
from barberopt.inventory.access import lock_inventory, require_catalog
from barberopt.inventory.camouflage_procedure_models import InventoryCamouflageRule
from barberopt.inventory.camouflage_procedure_schemas import (
    BASIS_POINTS,
    AppliedRule,
    ProcedureKind,
    RewardPreview,
    RewardPreviewInput,
    RewardResult,
    RuleParameters,
    RuleView,
)
from barberopt.inventory.camouflage_stock_schemas import CamouflageSystem
from barberopt.organizations.models import Organization

SYSTEMS: tuple[CamouflageSystem, ...] = ("american_crew", "kondor")


def require_procedure_reader(session: Session, account: Account) -> None:
    if account.role not in (Role.OWNER, Role.MASTER):
        raise APIError(403, "camouflage_forbidden", "недостаточно полномочий")
    require_catalog(session, account)


def require_camouflage_owner(account: Account) -> None:
    if account.disabled_at is not None:
        raise unauthorized()
    if account.role != Role.OWNER:
        raise APIError(403, "camouflage_forbidden", "требуются полномочия владельца")


def _baseline(
    session: Session, account: Account, system: CamouflageSystem
) -> InventoryCamouflageRule:
    organization = session.get(Organization, account.organization_id)
    if organization is None:
        raise APIError(404, "organization_unavailable", "организация недоступна")
    return InventoryCamouflageRule(
        organization_id=organization.id,
        system=system,
        version=1,
        effective_at=organization.created_at,
        published_by_account_id=None,
        head_dye_ml=70,
        head_developer_ml=70,
        beard_dye_ml=15,
        beard_developer_ml=15,
        fixed_deduction_kopecks=30_000 if system == "kondor" else 50_000,
        reward_rate_bps=4_500,
    )


def current_rule(
    session: Session, account: Account, system: CamouflageSystem, at: datetime
) -> InventoryCamouflageRule:
    table = InventoryCamouflageRule
    current = session.scalar(
        select(table)
        .where(
            table.organization_id == account.organization_id,
            table.system == system,
            table.effective_at <= at,
        )
        .order_by(table.version.desc())
        .limit(1)
    )
    return current if current is not None else _baseline(session, account, system)


def persist_rule(session: Session, rule: InventoryCamouflageRule) -> None:
    """Materialize baseline on first use while holding the organization lock."""
    if rule not in session:
        session.add(rule)
        session.flush()


def publish_rule(
    session: Session,
    account: Account,
    system: CamouflageSystem,
    parameters: RuleParameters,
) -> RuleView:
    require_camouflage_owner(account)
    lock_inventory(session, account.organization_id)
    now = datetime.now(UTC)
    latest = current_rule(session, account, system, now)
    persist_rule(session, latest)
    values = parameters.model_dump()
    if all(getattr(latest, name) == value for name, value in values.items()):
        return rule_view(latest)
    version = InventoryCamouflageRule(
        organization_id=account.organization_id,
        system=system,
        version=latest.version + 1,
        effective_at=now,
        published_by_account_id=account.id,
        **values,
    )
    session.add(version)
    session.flush()
    return rule_view(version)


def rule_view(row: InventoryCamouflageRule) -> RuleView:
    return RuleView.model_validate(row, from_attributes=True)


def rule_history(
    session: Session,
    account: Account,
    system: CamouflageSystem,
    *,
    offset: int,
    limit: int,
) -> list[RuleView]:
    require_procedure_reader(session, account)
    table = InventoryCamouflageRule
    query = select(table).where(
        table.organization_id == account.organization_id, table.system == system
    )
    rows = session.scalars(
        query.order_by(table.version.desc()).offset(offset).limit(limit)
    ).all()
    if not rows and offset == 0:
        return [rule_view(_baseline(session, account, system))]
    return [rule_view(row) for row in rows]


def active_rules(session: Session, account: Account) -> list[RuleView]:
    require_procedure_reader(session, account)
    now = datetime.now(UTC)
    return [
        rule_view(current_rule(session, account, system, now)) for system in SYSTEMS
    ]


def apply_rule(row: InventoryCamouflageRule, kind: ProcedureKind) -> AppliedRule:
    head = kind == "head"
    return AppliedRule(
        system=row.system,
        procedure_kind=kind,
        version=row.version,
        effective_at=row.effective_at,
        dye_ml=row.head_dye_ml if head else row.beard_dye_ml,
        developer_ml=row.head_developer_ml if head else row.beard_developer_ml,
        fixed_deduction_kopecks=row.fixed_deduction_kopecks,
        reward_rate_bps=row.reward_rate_bps,
    )


def calculate_reward(price_kopecks: int | None, rule: AppliedRule) -> RewardResult:
    if price_kopecks is None:
        return RewardResult(
            service_price_kopecks=None, status="unknown_price", reward_kopecks=None
        )
    base = price_kopecks - rule.fixed_deduction_kopecks
    if base < 0:
        return RewardResult(
            service_price_kopecks=price_kopecks,
            status="owner_decision",
            reward_kopecks=None,
        )
    # Nonnegative rational number, rounded to the closest kopeck with ties upwards.
    amount = (base * rule.reward_rate_bps + BASIS_POINTS // 2) // BASIS_POINTS
    return RewardResult(
        service_price_kopecks=price_kopecks, status="calculated", reward_kopecks=amount
    )


def reward_preview(
    session: Session, account: Account, request: RewardPreviewInput
) -> RewardPreview:
    require_procedure_reader(session, account)
    version = current_rule(session, account, request.system, datetime.now(UTC))
    rule = apply_rule(version, request.procedure_kind)
    return RewardPreview(
        rule=rule, reward=calculate_reward(request.service_price_kopecks, rule)
    )
