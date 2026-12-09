from uuid import UUID

from fastapi import APIRouter

from barberopt.auth.dependencies import CurrentAccount
from barberopt.db import DatabaseSession
from barberopt.inventory.access import lock_inventory
from barberopt.inventory.camouflage_procedure_schemas import (
    ProcedureConfirmation,
    ProcedureInput,
    ProcedurePreview,
    ProcedureView,
)
from barberopt.inventory.operations_api import mutation_header
from barberopt.inventory.operations_schemas import InventoryError, OperationPreview
from barberopt.scheduling.workday_access import get_workday
from barberopt.scheduling.workday_inventory import (
    attach_workday_camouflage,
    attach_workday_sale,
    confirm_workday_camouflage,
    confirm_workday_sale,
    preview_sale_resolution,
    preview_workday_camouflage,
    preview_workday_sale,
    report_sale_shortage,
    resolve_sale_shortage,
    workday_stock_snapshot,
)
from barberopt.scheduling.workday_inventory_schemas import (
    WorkdaySaleConfirmation,
    WorkdaySaleFact,
    WorkdaySaleInput,
    WorkdaySaleResolution,
    WorkdaySaleShortageInput,
    WorkdayStockSnapshot,
)

router = APIRouter(
    prefix="/workdays",
    tags=["склад рабочего дня"],
    responses={
        401: {"model": InventoryError, "description": "требуется вход"},
        403: {
            "model": InventoryError,
            "description": "операция доступна мастеру смены",
        },
        404: {
            "model": InventoryError,
            "description": "смена или складской факт недоступны",
        },
        409: {
            "model": InventoryError,
            "description": "операция конфликтует с отчётом или складом",
        },
        422: {"model": InventoryError, "description": "проверьте параметры операции"},
    },
)


@router.get(
    "/{workday_id}/stock", summary="складские факты и варианты привязки за смену"
)
def stock(
    workday_id: UUID, account: CurrentAccount, session: DatabaseSession
) -> WorkdayStockSnapshot:
    lock_inventory(session, account.organization_id)
    return workday_stock_snapshot(session, get_workday(session, account, workday_id))


@router.post(
    "/{workday_id}/sales/preview",
    summary="предпросмотр продажи за смену",
    openapi_extra=mutation_header,
)
def sale_preview(
    workday_id: UUID,
    request: WorkdaySaleInput,
    account: CurrentAccount,
    session: DatabaseSession,
) -> OperationPreview:
    return preview_workday_sale(session, account, workday_id, request)


@router.post(
    "/{workday_id}/sales",
    summary="провести и привязать продажу за смену",
    openapi_extra=mutation_header,
)
def sale(
    workday_id: UUID,
    request: WorkdaySaleConfirmation,
    account: CurrentAccount,
    session: DatabaseSession,
) -> WorkdaySaleFact:
    result = confirm_workday_sale(session, account, workday_id, request)
    session.commit()
    return result


@router.put(
    "/{workday_id}/sales/{operation_id}",
    summary="явная привязка ранее проведённой продажи",
    openapi_extra=mutation_header,
)
def attach_sale(
    workday_id: UUID,
    operation_id: UUID,
    account: CurrentAccount,
    session: DatabaseSession,
) -> WorkdaySaleFact:
    result = attach_workday_sale(session, account, workday_id, operation_id)
    session.commit()
    return result


@router.post(
    "/{workday_id}/sales/shortages",
    summary="подтвердить состоявшуюся продажу при складской нехватке",
    openapi_extra=mutation_header,
)
def shortage(
    workday_id: UUID,
    request: WorkdaySaleShortageInput,
    account: CurrentAccount,
    session: DatabaseSession,
) -> WorkdaySaleFact:
    result = report_sale_shortage(session, account, workday_id, request)
    session.commit()
    return result


@router.post(
    "/{workday_id}/sales/shortages/{shortage_id}/preview",
    summary="предпросмотр проведения ранее зарегистрированной нехватки",
    openapi_extra=mutation_header,
)
def resolution_preview(
    workday_id: UUID,
    shortage_id: UUID,
    account: CurrentAccount,
    session: DatabaseSession,
) -> OperationPreview:
    return preview_sale_resolution(session, account, workday_id, shortage_id)


@router.post(
    "/{workday_id}/sales/shortages/{shortage_id}/resolve",
    summary="провести зарегистрированную продажу после сверки склада",
    openapi_extra=mutation_header,
)
def resolution(
    workday_id: UUID,
    shortage_id: UUID,
    request: WorkdaySaleResolution,
    account: CurrentAccount,
    session: DatabaseSession,
) -> WorkdaySaleFact:
    result = resolve_sale_shortage(session, account, workday_id, shortage_id, request)
    session.commit()
    return result


@router.post(
    "/{workday_id}/camouflage/preview",
    summary="предпросмотр пропущенной процедуры камуфляжа",
    openapi_extra=mutation_header,
)
def camouflage_preview(
    workday_id: UUID,
    procedure: ProcedureInput,
    account: CurrentAccount,
    session: DatabaseSession,
) -> ProcedurePreview:
    return preview_workday_camouflage(session, account, workday_id, procedure)


@router.post(
    "/{workday_id}/camouflage",
    summary="подтвердить и привязать фактический камуфляж",
    openapi_extra=mutation_header,
)
def camouflage(
    workday_id: UUID,
    request: ProcedureConfirmation,
    account: CurrentAccount,
    session: DatabaseSession,
) -> ProcedureView:
    result = confirm_workday_camouflage(session, account, workday_id, request)
    session.commit()
    return result


@router.put(
    "/{workday_id}/camouflage/{procedure_id}",
    summary="явная привязка ранее подтверждённой процедуры",
    openapi_extra=mutation_header,
)
def attach_camouflage(
    workday_id: UUID,
    procedure_id: UUID,
    account: CurrentAccount,
    session: DatabaseSession,
) -> ProcedureView:
    result = attach_workday_camouflage(session, account, workday_id, procedure_id)
    session.commit()
    return result
