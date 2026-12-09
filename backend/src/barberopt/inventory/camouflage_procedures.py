"""Stock deduction starts only after an authorized confirmation of actual work."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from hmac import compare_digest
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, Role
from barberopt.errors import APIError
from barberopt.inventory.access import (
    accessible_branch_ids,
    lock_inventory,
    require_branch,
)
from barberopt.inventory.camouflage_dikidi import ScopedProcedureLink, resolve_link
from barberopt.inventory.camouflage_procedure_models import (
    InventoryCamouflagePosting,
    InventoryCamouflageProcedure,
    InventoryCamouflageRule,
)
from barberopt.inventory.camouflage_procedure_schemas import (
    AppliedRule,
    DikidiProcedureView,
    NormativeConsumptionRow,
    PhysicalOpening,
    PostingStatus,
    ProcedureConfirmation,
    ProcedureInput,
    ProcedureKind,
    ProcedurePostingView,
    ProcedurePreview,
    ProcedureView,
    ReconciliationConfirmation,
    RewardResult,
)
from barberopt.inventory.camouflage_rules import (
    apply_rule,
    calculate_reward,
    current_rule,
    persist_rule,
    require_procedure_reader,
)
from barberopt.inventory.camouflage_stock import (
    ConsumptionPlan,
    plan_camouflage_consumption,
    post_camouflage_consumption,
)
from barberopt.inventory.camouflage_stock_schemas import (
    CamouflageShortage,
    CamouflageSystem,
)
from barberopt.inventory.models import InventoryProduct


@dataclass(frozen=True, slots=True)
class Preparation:
    version: InventoryCamouflageRule
    link: ScopedProcedureLink | None
    plan: ConsumptionPlan
    preview: ProcedurePreview


@dataclass(frozen=True, slots=True)
class ProcedureFilters:
    branch_id: UUID | None = None
    employee_id: UUID | None = None
    dye_product_id: UUID | None = None
    system: CamouflageSystem | None = None
    procedure_kind: ProcedureKind | None = None
    since: datetime | None = None
    until: datetime | None = None


def _digest(*parts: object) -> str:
    payload = json.dumps(
        parts, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return sha256(payload.encode()).hexdigest()


def _confirmation_employee(session: Session, account: Account, branch_id: UUID) -> UUID:
    if account.role != Role.MASTER or account.employee_id is None:
        raise APIError(
            403,
            "camouflage_confirmation_forbidden",
            "фактическую процедуру подтверждает выполнивший её мастер",
        )
    require_branch(session, account, branch_id, action="issue")
    return account.employee_id


def _plan(
    session: Session,
    account: Account,
    *,
    branch_id: UUID,
    dye_product_id: UUID,
    developer_product_id: UUID,
    rule: AppliedRule,
    opening: PhysicalOpening,
) -> ConsumptionPlan:
    return plan_camouflage_consumption(
        session,
        account,
        branch_id=branch_id,
        system=rule.system,
        dye_product_id=dye_product_id,
        developer_product_id=developer_product_id,
        dye_ml=rule.dye_ml,
        developer_ml=rule.developer_ml,
        open_dye_packages=opening.dye_packages,
        open_developer_packages=opening.developer_packages,
    )


def _preview(
    rule: AppliedRule, reward: RewardResult, plan: ConsumptionPlan, token: str
) -> ProcedurePreview:
    return ProcedurePreview(
        rule=rule,
        reward=reward,
        can_post=not plan.shortages,
        shortages=list(plan.shortages),
        preview_token=token,
    )


def _prepare(
    session: Session,
    account: Account,
    procedure: ProcedureInput,
    employee_id: UUID,
    *,
    digest: str,
    at: datetime,
    confirm: bool = False,
) -> Preparation:
    if procedure.occurred_at > at:
        raise APIError(
            422, "camouflage_future_procedure", "время процедуры ещё не наступило"
        )

    link = resolve_link(session, account, employee_id, procedure, lock_visit=confirm)
    version = current_rule(session, account, procedure.system, at)
    rule = apply_rule(version, procedure.procedure_kind)
    reward = calculate_reward(procedure.service_price_kopecks, rule)
    plan = _plan(
        session,
        account,
        branch_id=procedure.branch_id,
        dye_product_id=procedure.dye_product_id,
        developer_product_id=procedure.developer_product_id,
        rule=rule,
        opening=procedure.opening,
    )
    token = _digest(
        "camouflage-preview-v1",
        str(account.organization_id),
        str(account.id),
        digest,
        rule.model_dump(mode="json"),
        plan.fingerprint,
        link.external.model_dump(mode="json") if link is not None else None,
    )
    return Preparation(version, link, plan, _preview(rule, reward, plan, token))


def preview_procedure(
    session: Session, account: Account, procedure: ProcedureInput
) -> ProcedurePreview:
    employee_id = _confirmation_employee(session, account, procedure.branch_id)
    return _prepare(
        session,
        account,
        procedure,
        employee_id,
        digest=_digest(procedure.model_dump(mode="json")),
        at=datetime.now(UTC),
    ).preview


def _existing_confirmation(
    session: Session,
    account: Account,
    occurrence_id: UUID,
    digest: str,
    employee_id: UUID,
    branch_id: UUID,
) -> InventoryCamouflageProcedure | None:
    table = InventoryCamouflageProcedure
    existing = session.scalar(
        select(table).where(
            table.organization_id == account.organization_id,
            table.occurrence_id == occurrence_id,
        )
    )
    if existing is not None and (
        existing.employee_id != employee_id
        or existing.branch_id != branch_id
        or not compare_digest(existing.request_digest, digest)
    ):
        raise APIError(
            409,
            "camouflage_occurrence_conflict",
            "идентификатор процедуры уже использован для другого подтверждения",
        )
    return existing


def _require_unused_line(session: Session, link: ScopedProcedureLink | None) -> None:
    if link is None:
        return
    table = InventoryCamouflageProcedure
    confirmed_lines = {
        (service_id, ordinal)
        for service_id, ordinal in session.execute(
            select(table.dikidi_service_id, table.dikidi_service_ordinal).where(
                table.dikidi_source_id == link.source_id,
                table.dikidi_visit_id == link.external.external_visit_id,
            )
        )
    }
    for service_id, ordinal in confirmed_lines:
        observed_count = link.observed_service_counts.get(service_id)
        if observed_count is None or ordinal > observed_count:
            raise APIError(
                409,
                "camouflage_composition_unconfirmed",
                "состав визита DIKIDI изменился после подтверждения услуги, нужна сверка",
            )
    if (
        link.external.external_service_id,
        link.external.service_ordinal,
    ) in confirmed_lines:
        raise APIError(
            409, "camouflage_line_conflict", "позиция визита уже подтверждена"
        )


def _require_fresh(token: str, preview: ProcedurePreview) -> None:
    if not compare_digest(token, preview.preview_token):
        raise APIError(
            409,
            "camouflage_stale_preview",
            "данные изменились, обновите предпросмотр",
        )


def _shade(session: Session, organization_id: UUID, product_id: UUID) -> str:
    product = session.scalar(
        select(InventoryProduct).where(
            InventoryProduct.organization_id == organization_id,
            InventoryProduct.id == product_id,
        )
    )
    if product is None:
        raise APIError(404, "camouflage_product_unavailable", "краситель недоступен")
    return product.variant or product.name


def _require_physical_receipt(opening: PhysicalOpening, confirmed: bool) -> None:
    if (opening.dye_packages or opening.developer_packages) and not confirmed:
        raise APIError(
            422,
            "camouflage_receipt_confirmation_required",
            "подтвердите физическое получение новых упаковок",
        )


def confirm_procedure(
    session: Session, account: Account, request: ProcedureConfirmation
) -> ProcedureView:
    if not request.actually_performed:
        raise APIError(
            422,
            "camouflage_confirmation_required",
            "подтвердите фактически выполненную процедуру",
        )
    procedure = request.procedure
    _require_physical_receipt(procedure.opening, request.physical_receipt_confirmed)
    lock_inventory(session, account.organization_id)
    employee_id = _confirmation_employee(session, account, procedure.branch_id)
    digest = _digest(procedure.model_dump(mode="json"))
    existing = _existing_confirmation(
        session,
        account,
        procedure.occurrence_id,
        digest,
        employee_id,
        procedure.branch_id,
    )
    if existing is not None:
        return procedure_view(existing, _posting(session, existing))

    at = datetime.now(UTC)
    prepared = _prepare(
        session, account, procedure, employee_id, digest=digest, at=at, confirm=True
    )
    _require_fresh(request.preview_token, prepared.preview)
    _require_unused_line(session, prepared.link)
    persist_rule(session, prepared.version)
    applied, reward = prepared.preview.rule, prepared.preview.reward
    external = prepared.link.external if prepared.link is not None else None
    row = InventoryCamouflageProcedure(
        organization_id=account.organization_id,
        occurrence_id=procedure.occurrence_id,
        branch_id=procedure.branch_id,
        employee_id=employee_id,
        confirmed_by_account_id=account.id,
        occurred_at=procedure.occurred_at,
        confirmed_at=at,
        request_digest=digest,
        system=applied.system,
        procedure_kind=applied.procedure_kind,
        dye_product_id=procedure.dye_product_id,
        developer_product_id=procedure.developer_product_id,
        shade=_shade(session, account.organization_id, procedure.dye_product_id),
        rule_version=applied.version,
        rule_effective_at=applied.effective_at,
        dye_ml=applied.dye_ml,
        developer_ml=applied.developer_ml,
        fixed_deduction_kopecks=applied.fixed_deduction_kopecks,
        reward_rate_bps=applied.reward_rate_bps,
        service_price_kopecks=reward.service_price_kopecks,
        reward_status=reward.status,
        reward_kopecks=reward.reward_kopecks,
        initial_dye_packages=procedure.opening.dye_packages,
        initial_developer_packages=procedure.opening.developer_packages,
        initial_shortages=[
            shortage.model_dump(mode="json") for shortage in prepared.preview.shortages
        ],
        dikidi_connection_id=external.connection_id if external is not None else None,
        dikidi_project_id=external.project_id if external is not None else None,
        dikidi_source_id=prepared.link.source_id if prepared.link is not None else None,
        dikidi_service_id=external.external_service_id
        if external is not None
        else None,
        dikidi_visit_id=external.external_visit_id if external is not None else None,
        dikidi_line_id=external.line_id if external is not None else None,
        dikidi_service_ordinal=external.service_ordinal
        if external is not None
        else None,
        dikidi_visit_revision=external.visit_revision if external is not None else None,
    )
    session.add(row)
    session.flush()
    posting = None
    if not prepared.plan.shortages:
        posting = _post(session, account, row, prepared.plan, digest, reason=None)
    return procedure_view(row, posting)


def _posting(
    session: Session, row: InventoryCamouflageProcedure
) -> InventoryCamouflagePosting | None:
    return session.get(InventoryCamouflagePosting, (row.organization_id, row.id))


def _post(
    session: Session,
    account: Account,
    row: InventoryCamouflageProcedure,
    plan: ConsumptionPlan,
    digest: str,
    *,
    reason: str | None,
) -> InventoryCamouflagePosting:
    operation = post_camouflage_consumption(
        session, account, plan=plan, key=f"procedure:{row.id}", request_digest=digest
    )
    posting = InventoryCamouflagePosting(
        organization_id=row.organization_id,
        procedure_id=row.id,
        operation_id=operation.id,
        actor_account_id=account.id,
        posted_at=operation.occurred_at,
        reason=reason,
    )
    session.add(posting)
    session.flush()
    return posting


def _stored_rule(row: InventoryCamouflageProcedure) -> AppliedRule:
    return AppliedRule(
        system=row.system,
        procedure_kind=row.procedure_kind,
        version=row.rule_version,
        effective_at=row.rule_effective_at,
        dye_ml=row.dye_ml,
        developer_ml=row.developer_ml,
        fixed_deduction_kopecks=row.fixed_deduction_kopecks,
        reward_rate_bps=row.reward_rate_bps,
    )


def _stored_reward(row: InventoryCamouflageProcedure) -> RewardResult:
    return RewardResult(
        service_price_kopecks=row.service_price_kopecks,
        status=row.reward_status,
        reward_kopecks=row.reward_kopecks,
    )


def procedure_view(
    row: InventoryCamouflageProcedure, posting: InventoryCamouflagePosting | None
) -> ProcedureView:
    link = None
    if row.dikidi_connection_id is not None:
        link = DikidiProcedureView(
            connection_id=row.dikidi_connection_id,
            external_service_id=row.dikidi_service_id,
            external_visit_id=row.dikidi_visit_id,
            line_id=row.dikidi_line_id,
            service_ordinal=row.dikidi_service_ordinal,
            project_id=row.dikidi_project_id,
            visit_revision=row.dikidi_visit_revision,
        )
    return ProcedureView(
        id=row.id,
        occurrence_id=row.occurrence_id,
        branch_id=row.branch_id,
        employee_id=row.employee_id,
        confirmed_by_account_id=row.confirmed_by_account_id,
        occurred_at=row.occurred_at,
        confirmed_at=row.confirmed_at,
        dye_product_id=row.dye_product_id,
        developer_product_id=row.developer_product_id,
        shade=row.shade,
        rule=_stored_rule(row),
        reward=_stored_reward(row),
        dikidi=link,
        initial_opening=PhysicalOpening(
            dye_packages=row.initial_dye_packages,
            developer_packages=row.initial_developer_packages,
        ),
        initial_shortages=[
            CamouflageShortage.model_validate(item) for item in row.initial_shortages
        ],
        status="posted" if posting is not None else "reconciliation_required",
        posting=(
            ProcedurePostingView.model_validate(posting, from_attributes=True)
            if posting is not None
            else None
        ),
    )


def _get(
    session: Session, account: Account, procedure_id: UUID
) -> InventoryCamouflageProcedure:
    require_procedure_reader(session, account)
    table = InventoryCamouflageProcedure
    query = select(table).where(
        table.organization_id == account.organization_id,
        table.id == procedure_id,
        table.branch_id.in_(accessible_branch_ids(session, account)),
    )
    if account.role == Role.MASTER:
        query = query.where(table.employee_id == account.employee_id)
    row = session.scalar(query)
    if row is None:
        raise APIError(404, "camouflage_procedure_unavailable", "процедура недоступна")
    return row


def get_procedure(
    session: Session, account: Account, procedure_id: UUID
) -> ProcedureView:
    row = _get(session, account, procedure_id)
    return procedure_view(row, _posting(session, row))


def _prepare_reconciliation(
    session: Session,
    account: Account,
    row: InventoryCamouflageProcedure,
    opening: PhysicalOpening,
) -> tuple[ProcedurePreview, ConsumptionPlan]:
    rule = _stored_rule(row)
    plan = _plan(
        session,
        account,
        branch_id=row.branch_id,
        dye_product_id=row.dye_product_id,
        developer_product_id=row.developer_product_id,
        rule=rule,
        opening=opening,
    )
    token = _digest(
        "camouflage-reconciliation-v1",
        str(account.organization_id),
        str(account.id),
        str(row.id),
        row.request_digest,
        opening.model_dump(mode="json"),
        plan.fingerprint,
    )
    return _preview(rule, _stored_reward(row), plan, token), plan


def preview_reconciliation(
    session: Session, account: Account, procedure_id: UUID, opening: PhysicalOpening
) -> ProcedurePreview:
    row = _get(session, account, procedure_id)
    if _posting(session, row) is not None:
        raise APIError(409, "camouflage_procedure_posted", "расход уже проведён")
    preview, _ = _prepare_reconciliation(session, account, row, opening)
    return preview


def reconcile_procedure(
    session: Session,
    account: Account,
    procedure_id: UUID,
    request: ReconciliationConfirmation,
) -> ProcedureView:
    _require_physical_receipt(request.opening, request.physical_receipt_confirmed)
    lock_inventory(session, account.organization_id)
    row = _get(session, account, procedure_id)
    existing = _posting(session, row)
    if existing is not None:
        return procedure_view(row, existing)
    preview, plan = _prepare_reconciliation(session, account, row, request.opening)
    _require_fresh(request.preview_token, preview)
    if preview.shortages:
        raise APIError(
            409,
            "camouflage_reconciliation_pending",
            "складская сверка ещё требуется",
            details={
                "shortages": [
                    item.model_dump(mode="json") for item in preview.shortages
                ]
            },
        )
    posting = _post(
        session,
        account,
        row,
        plan,
        _digest(
            "camouflage-reconciliation",
            row.request_digest,
            request.model_dump(mode="json"),
        ),
        reason=request.reason,
    )
    return procedure_view(row, posting)


def _filters(session: Session, account: Account, filters: ProcedureFilters) -> list:
    require_procedure_reader(session, account)
    if (
        filters.since is not None
        and filters.until is not None
        and filters.since >= filters.until
    ):
        raise APIError(422, "camouflage_invalid_period", "укажите непустой период")
    if filters.branch_id is not None:
        require_branch(session, account, filters.branch_id)
    if account.role == Role.MASTER and filters.employee_id not in {
        None,
        account.employee_id,
    }:
        raise APIError(403, "camouflage_forbidden", "процедуры сотрудника недоступны")

    table = InventoryCamouflageProcedure
    predicates = [
        table.organization_id == account.organization_id,
        table.branch_id.in_(accessible_branch_ids(session, account)),
    ]
    employee_id = (
        account.employee_id if account.role == Role.MASTER else filters.employee_id
    )
    predicates.extend(
        column == value
        for column, value in (
            (table.branch_id, filters.branch_id),
            (table.employee_id, employee_id),
            (table.dye_product_id, filters.dye_product_id),
            (table.system, filters.system),
            (table.procedure_kind, filters.procedure_kind),
        )
        if value is not None
    )
    if filters.since is not None:
        predicates.append(table.occurred_at >= filters.since)
    if filters.until is not None:
        predicates.append(table.occurred_at < filters.until)
    return predicates


def list_procedures(
    session: Session,
    account: Account,
    filters: ProcedureFilters,
    *,
    status: PostingStatus | None,
    offset: int,
    limit: int,
) -> list[ProcedureView]:
    table, posting = InventoryCamouflageProcedure, InventoryCamouflagePosting
    query = (
        select(table, posting)
        .outerjoin(posting)
        .where(*_filters(session, account, filters))
        .order_by(table.occurred_at.desc(), table.id)
        .offset(offset)
        .limit(limit)
    )
    if status == "posted":
        query = query.where(posting.operation_id.is_not(None))
    elif status == "reconciliation_required":
        query = query.where(posting.operation_id.is_(None))
    return [procedure_view(row, record) for row, record in session.execute(query)]


def normative_consumption(
    session: Session,
    account: Account,
    filters: ProcedureFilters,
    *,
    offset: int,
    limit: int,
) -> list[NormativeConsumptionRow]:
    table = InventoryCamouflageProcedure
    dimensions = (
        table.branch_id,
        table.employee_id,
        table.system,
        table.procedure_kind,
        table.dye_product_id,
        table.shade,
    )
    result = session.execute(
        select(
            *dimensions,
            func.count(table.id).label("procedures"),
            func.sum(table.dye_ml).label("normative_dye_ml"),
            func.sum(table.developer_ml).label("normative_developer_ml"),
        )
        .join(InventoryCamouflagePosting)
        .where(*_filters(session, account, filters))
        .group_by(*dimensions)
        .order_by(*dimensions)
        .offset(offset)
        .limit(limit)
    )
    return [NormativeConsumptionRow.model_validate(row) for row in result.mappings()]
