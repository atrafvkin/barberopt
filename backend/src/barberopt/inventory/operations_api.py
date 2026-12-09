from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import AwareDatetime

from barberopt.auth.dependencies import CurrentAccount
from barberopt.auth.models import Role
from barberopt.db import DatabaseSession
from barberopt.errors import APIError
from barberopt.inventory.balances import (
    BalanceSummary,
    BalanceView,
    LastMovement,
    Reconciliation,
    ReplenishmentView,
    journal,
    last_movement,
    list_balances,
    reconcile,
    replenishment,
    summarize_balances,
)
from barberopt.inventory.ledger import (
    post_operation,
    posted_operation_view,
    preview_operation,
)
from barberopt.inventory.operations_schemas import (
    InventoryError,
    OperationInput,
    OperationKind,
    OperationPreview,
    OperationView,
    PostOperation,
    Sale,
)
from barberopt.scheduling.workday_inventory import (
    link_current_sale,
    prepare_native_sale,
)

router = APIRouter(
    prefix="/inventory",
    tags=["склад"],
    responses={
        401: {"model": InventoryError, "description": "требуется вход"},
        403: {"model": InventoryError, "description": "филиал или операция недоступны"},
        404: {"model": InventoryError, "description": "товар или место не найдены"},
        409: {
            "model": InventoryError,
            "description": "операция конфликтует с состоянием склада",
        },
        422: {"model": InventoryError, "description": "проверьте параметры операции"},
        503: {"model": InventoryError, "description": "склад временно недоступен"},
    },
)
mutation_header = {
    "parameters": [
        {
            "name": "X-Barberopt-Request",
            "in": "header",
            "required": True,
            "schema": {"type": "string", "enum": ["1"]},
        },
    ],
}
Offset = Annotated[int, Query(ge=0)]
Limit = Annotated[int, Query(ge=1, le=200)]


@router.post(
    "/operations/preview",
    summary="предпросмотр движений",
    description="возвращает актуальные количества, пересчёт упаковок и токен предпросмотра",
    openapi_extra=mutation_header,
)
def preview(
    operation: OperationInput, account: CurrentAccount, session: DatabaseSession
) -> OperationPreview:
    return preview_operation(session, account, operation)


@router.post(
    "/operations",
    summary="проведение движения после предпросмотра",
    description="повтор успешного запроса с тем же ключом и операцией возвращает проведённый документ",
    openapi_extra=mutation_header,
)
def post(
    command: PostOperation, account: CurrentAccount, session: DatabaseSession
) -> OperationView:
    if isinstance(command.operation, Sale):
        prepare_native_sale(session, account, command.key)
    posted = post_operation(session, account, command)
    if isinstance(command.operation, Sale):
        link_current_sale(session, account, posted)
    view = posted_operation_view(session, posted)
    session.commit()
    return view


@router.get("/balances", summary="остатки по физическим местам")
def places(
    account: CurrentAccount,
    session: DatabaseSession,
    branch_id: UUID | None = None,
    product_id: UUID | None = None,
    category_id: UUID | None = None,
    location_id: UUID | None = None,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[BalanceView]:
    return list_balances(
        session,
        account,
        branch_id=branch_id,
        product_id=product_id,
        category_id=category_id,
        location_id=location_id,
        offset=offset,
        limit=limit,
    )


@router.get(
    "/balances/summary", summary="суммарный закрытый запас и материалы в работе"
)
def summary(
    account: CurrentAccount,
    session: DatabaseSession,
    branch_id: UUID | None = None,
    product_id: UUID | None = None,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[BalanceSummary]:
    return summarize_balances(
        session,
        account,
        branch_id=branch_id,
        product_id=product_id,
        offset=offset,
        limit=limit,
    )


@router.get(
    "/last-movement", summary="последнее движение и пополнение физического места"
)
def last(
    account: CurrentAccount,
    session: DatabaseSession,
    product_id: UUID,
    location_id: UUID,
) -> LastMovement:
    return last_movement(
        session, account, product_id=product_id, location_id=location_id
    )


@router.get(
    "/replenishment", summary="товары к пополнению и доступные остатки филиалов"
)
def needed(
    account: CurrentAccount,
    session: DatabaseSession,
    branch_id: UUID | None = None,
    include_unknown: bool = False,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[ReplenishmentView]:
    return replenishment(
        session,
        account,
        branch_id=branch_id,
        include_unknown=include_unknown,
        offset=offset,
        limit=limit,
    )


@router.get("/operations", summary="журнал движений")
def history(
    account: CurrentAccount,
    session: DatabaseSession,
    branch_id: UUID | None = None,
    product_id: UUID | None = None,
    category_id: UUID | None = None,
    location_id: UUID | None = None,
    actor_account_id: UUID | None = None,
    actor_employee_id: UUID | None = None,
    kind: OperationKind | None = None,
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[OperationView]:
    return journal(
        session,
        account,
        branch_id=branch_id,
        product_id=product_id,
        category_id=category_id,
        location_id=location_id,
        actor_account_id=actor_account_id,
        actor_employee_id=actor_employee_id,
        kind=kind,
        since=since,
        until=until,
        offset=offset,
        limit=limit,
    )


@router.get("/sales", summary="складские продажи мастера за период")
def sales(
    account: CurrentAccount,
    session: DatabaseSession,
    seller_employee_id: UUID | None = None,
    branch_id: UUID | None = None,
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[OperationView]:
    if account.role == Role.MASTER:
        if seller_employee_id is not None and seller_employee_id != account.employee_id:
            raise APIError(403, "inventory_forbidden", "продажи сотрудника недоступны")
        seller_employee_id = account.employee_id
    return journal(
        session,
        account,
        branch_id=branch_id,
        kind="sale",
        seller_employee_id=seller_employee_id,
        since=since,
        until=until,
        offset=offset,
        limit=limit,
    )


@router.get("/balances/reconciliation", summary="сверка остатков с журналом")
def reconciliation(account: CurrentAccount, session: DatabaseSession) -> Reconciliation:
    return reconcile(session, account)
