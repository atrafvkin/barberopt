from uuid import UUID

from fastapi import APIRouter
from sqlalchemy.orm import Session

from barberopt.auth.dependencies import OwnerAccount
from barberopt.db import DatabaseSession
from barberopt.finance import ledger
from barberopt.finance.models import FinanceOperation
from barberopt.finance.mutation_schemas import (
    AdjustmentInput,
    FinanceOperationView,
    OpeningInput,
    PayoutInput,
    PayoutPreview,
    PostPayout,
    ReverseInput,
)

router = APIRouter(prefix="/finance", tags=["финансовые операции"])
mutation_header = {
    "parameters": [
        {
            "name": "X-Barberopt-Request",
            "in": "header",
            "required": True,
            "schema": {"type": "string", "const": "1"},
        }
    ]
}


def _commit(session: Session, operation: FinanceOperation) -> FinanceOperationView:
    result = FinanceOperationView.model_validate(operation)
    session.commit()
    return result


@router.post(
    "/masters/{employee_id}/payouts/preview",
    summary="рассчитать выплату по текущему счёту мастера",
    openapi_extra=mutation_header,
)
def payout_preview(
    employee_id: UUID,
    payload: PayoutInput,
    account: OwnerAccount,
    session: DatabaseSession,
) -> PayoutPreview:
    return ledger.preview_payout(session, account, employee_id, payload, mode="payout")


@router.post(
    "/masters/{employee_id}/payouts",
    summary="зарегистрировать уже совершённую выплату",
    openapi_extra=mutation_header,
)
def payout(
    employee_id: UUID,
    payload: PostPayout,
    account: OwnerAccount,
    session: DatabaseSession,
) -> FinanceOperationView:
    return _commit(
        session,
        ledger.post_payout(session, account, employee_id, payload, mode="payout"),
    )


@router.post(
    "/masters/{employee_id}/advances/preview",
    summary="рассчитать выплату с намеренной авансовой частью",
    openapi_extra=mutation_header,
)
def advance_preview(
    employee_id: UUID,
    payload: PayoutInput,
    account: OwnerAccount,
    session: DatabaseSession,
) -> PayoutPreview:
    return ledger.preview_payout(session, account, employee_id, payload, mode="advance")


@router.post(
    "/masters/{employee_id}/advances",
    summary="зарегистрировать уже выданный аванс в документе выплаты",
    openapi_extra=mutation_header,
)
def advance(
    employee_id: UUID,
    payload: PostPayout,
    account: OwnerAccount,
    session: DatabaseSession,
) -> FinanceOperationView:
    return _commit(
        session,
        ledger.post_payout(session, account, employee_id, payload, mode="advance"),
    )


@router.post(
    "/masters/{employee_id}/opening",
    summary="внести подтверждённое начальное состояние счёта",
    openapi_extra=mutation_header,
)
def opening(
    employee_id: UUID,
    payload: OpeningInput,
    account: OwnerAccount,
    session: DatabaseSession,
) -> FinanceOperationView:
    return _commit(session, ledger.post_opening(session, account, employee_id, payload))


@router.post(
    "/masters/{employee_id}/adjustments",
    summary="провести финансовую корректировку решением фаундера",
    openapi_extra=mutation_header,
)
def adjustment(
    employee_id: UUID,
    payload: AdjustmentInput,
    account: OwnerAccount,
    session: DatabaseSession,
) -> FinanceOperationView:
    return _commit(
        session, ledger.post_adjustment(session, account, employee_id, payload)
    )


@router.post(
    "/operations/{operation_id}/reverse",
    summary="компенсировать ошибочную финансовую запись отдельным решением",
    openapi_extra=mutation_header,
)
def reverse(
    operation_id: UUID,
    payload: ReverseInput,
    account: OwnerAccount,
    session: DatabaseSession,
) -> FinanceOperationView:
    return _commit(
        session, ledger.reverse_operation(session, account, operation_id, payload)
    )
