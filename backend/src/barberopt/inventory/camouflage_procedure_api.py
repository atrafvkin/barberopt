from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import AwareDatetime

from barberopt.auth.dependencies import CurrentAccount
from barberopt.db import DatabaseSession
from barberopt.inventory.camouflage_dikidi import list_mappings, put_mapping
from barberopt.inventory.camouflage_procedure_schemas import (
    DikidiMappingInput,
    DikidiMappingView,
    NormativeConsumptionRow,
    PhysicalOpening,
    PostingStatus,
    ProcedureConfirmation,
    ProcedureInput,
    ProcedureKind,
    ProcedurePreview,
    ProcedureView,
    ReconciliationConfirmation,
    RewardPreview,
    RewardPreviewInput,
    RuleParameters,
    RuleView,
)
from barberopt.inventory.camouflage_procedures import (
    ProcedureFilters,
    confirm_procedure,
    get_procedure,
    list_procedures,
    normative_consumption,
    preview_procedure,
    preview_reconciliation,
    reconcile_procedure,
)
from barberopt.inventory.camouflage_rules import (
    active_rules,
    publish_rule,
    reward_preview,
    rule_history,
)
from barberopt.inventory.camouflage_stock_schemas import CamouflageSystem
from barberopt.inventory.operations_api import Limit, Offset, mutation_header
from barberopt.inventory.operations_schemas import InventoryError
from barberopt.scheduling.workday_inventory import link_current_camouflage

router = APIRouter(
    prefix="/inventory/camouflage",
    tags=["камуфляж"],
    responses={
        401: {"model": InventoryError, "description": "требуется вход"},
        403: {"model": InventoryError, "description": "отсутствуют полномочия"},
        404: {"model": InventoryError, "description": "запись недоступна"},
        409: {
            "model": InventoryError,
            "description": "требуется повторный предпросмотр или сверка",
        },
        422: {"model": InventoryError, "description": "проверьте параметры операции"},
        503: {
            "model": InventoryError,
            "description": "база данных временно недоступна",
        },
    },
)


@router.get("/rules", summary="действующие нормы и правила вознаграждения")
def rules(account: CurrentAccount, session: DatabaseSession) -> list[RuleView]:
    return active_rules(session, account)


@router.get("/rules/{system}/versions", summary="история правил системы камуфляжа")
def versions(
    system: CamouflageSystem,
    account: CurrentAccount,
    session: DatabaseSession,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[RuleView]:
    return rule_history(session, account, system, offset=offset, limit=limit)


@router.post(
    "/rules/{system}/versions",
    summary="опубликовать новую версию правила",
    description="вступает в силу при публикации владельцем. ранее подтверждённые процедуры сохраняют прежнюю версию",
    status_code=201,
    openapi_extra=mutation_header,
)
def new_version(
    system: CamouflageSystem,
    request: RuleParameters,
    account: CurrentAccount,
    session: DatabaseSession,
) -> RuleView:
    view = publish_rule(session, account, system, request)
    session.commit()
    return view


@router.post(
    "/reward/preview",
    summary="предварительный расчёт вознаграждения за процедуру",
    description="сумма округляется до ближайшей копейки, половина вверх. расчёт не проводит выплату",
    openapi_extra=mutation_header,
)
def reward(
    request: RewardPreviewInput, account: CurrentAccount, session: DatabaseSession
) -> RewardPreview:
    return reward_preview(session, account, request)


@router.get("/dikidi-mappings", summary="привязки услуг одного проекта DIKIDI")
def mappings(
    connection_id: UUID,
    account: CurrentAccount,
    session: DatabaseSession,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[DikidiMappingView]:
    return list_mappings(session, account, connection_id, offset=offset, limit=limit)


@router.put(
    "/dikidi-mappings",
    summary="настроить привязку устойчивого ID услуги DIKIDI",
    description="привязка действует только в выбранном проекте. изменение привязки не проводит расход",
    openapi_extra=mutation_header,
)
def map_service(
    request: DikidiMappingInput, account: CurrentAccount, session: DatabaseSession
) -> DikidiMappingView:
    view = put_mapping(session, account, request)
    session.commit()
    return view


@router.post(
    "/procedures/preview",
    summary="предпросмотр расхода и вознаграждения",
    description="возвращает норму, нехватку объёма и токен для подтверждения фактической процедуры",
    openapi_extra=mutation_header,
)
def preview(
    procedure: ProcedureInput, account: CurrentAccount, session: DatabaseSession
) -> ProcedurePreview:
    return preview_procedure(session, account, procedure)


@router.post(
    "/procedures/confirm",
    summary="подтвердить фактически оказанную услугу",
    description=(
        "проводит расход обоих компонентов одной операцией. при нехватке сохраняет подтверждение "
        "со статусом складской сверки. для новой упаковки подтвердите физическое получение. "
        "повтор одного идентификатора возвращает ту же процедуру"
    ),
    openapi_extra=mutation_header,
)
def confirm(
    request: ProcedureConfirmation, account: CurrentAccount, session: DatabaseSession
) -> ProcedureView:
    view = confirm_procedure(session, account, request)
    link_current_camouflage(session, account, view)
    session.commit()
    return view


def period_filters(
    branch_id: UUID | None = None,
    employee_id: UUID | None = None,
    dye_product_id: UUID | None = None,
    system: CamouflageSystem | None = None,
    procedure_kind: ProcedureKind | None = None,
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
) -> ProcedureFilters:
    return ProcedureFilters(
        branch_id=branch_id,
        employee_id=employee_id,
        dye_product_id=dye_product_id,
        system=system,
        procedure_kind=procedure_kind,
        since=since,
        until=until,
    )


Filters = Annotated[ProcedureFilters, Depends(period_filters)]


@router.get("/procedures", summary="история подтверждений и складских расхождений")
def history(
    account: CurrentAccount,
    session: DatabaseSession,
    filters: Filters,
    status: PostingStatus | None = None,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[ProcedureView]:
    return list_procedures(
        session, account, filters, status=status, offset=offset, limit=limit
    )


@router.get(
    "/consumption",
    summary="проведённый нормативный расход",
    description="группы филиала, мастера, вида процедуры и красителя за полуоткрытый период",
)
def consumption(
    account: CurrentAccount,
    session: DatabaseSession,
    filters: Filters,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[NormativeConsumptionRow]:
    return normative_consumption(session, account, filters, offset=offset, limit=limit)


@router.get("/procedures/{procedure_id}", summary="подтверждённая процедура")
def procedure(
    procedure_id: UUID, account: CurrentAccount, session: DatabaseSession
) -> ProcedureView:
    return get_procedure(session, account, procedure_id)


@router.post(
    "/procedures/{procedure_id}/reconciliation/preview",
    summary="предпросмотр складской сверки процедуры",
    description="использует сохранённую при подтверждении норму и показывает актуальное наличие",
    openapi_extra=mutation_header,
)
def reconciliation_preview(
    procedure_id: UUID,
    opening: PhysicalOpening,
    account: CurrentAccount,
    session: DatabaseSession,
) -> ProcedurePreview:
    return preview_reconciliation(session, account, procedure_id, opening)


@router.post(
    "/procedures/{procedure_id}/reconciliation",
    summary="провести расход по процедуре после сверки",
    description="при достаточном остатке расход проводится один раз. причина и складская операция остаются в истории",
    openapi_extra=mutation_header,
)
def reconcile(
    procedure_id: UUID,
    request: ReconciliationConfirmation,
    account: CurrentAccount,
    session: DatabaseSession,
) -> ProcedureView:
    view = reconcile_procedure(session, account, procedure_id, request)
    session.commit()
    return view
