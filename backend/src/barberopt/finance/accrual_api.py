from typing import Literal
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel

from barberopt.auth.dependencies import CurrentAccount
from barberopt.db import DatabaseSession
from barberopt.finance.accrual import include_previous_report
from barberopt.inventory.operations_api import mutation_header
from barberopt.inventory.operations_schemas import Comment, InputModel

router = APIRouter(prefix="/finance", tags=["финансы"])


class BackfillReport(InputModel):
    report_version_id: UUID
    reason: Comment


class ReportInclusion(BaseModel):
    state: Literal["posted", "already_posted"]
    operation_id: UUID
    report_version_id: UUID
    amount_kopecks: int


@router.post(
    "/report-accruals/backfill",
    summary="включить сохранённый отчёт в финансовый журнал",
    description="владелец явно указывает последнюю полную версию и причину включения",
    openapi_extra=mutation_header,
)
def backfill_report(
    request: BackfillReport, account: CurrentAccount, session: DatabaseSession
) -> ReportInclusion:
    operation, created = include_previous_report(
        session, account, request.report_version_id, request.reason
    )
    view = ReportInclusion(
        state="posted" if created else "already_posted",
        operation_id=operation.id,
        report_version_id=request.report_version_id,
        amount_kopecks=operation.amount_kopecks,
    )
    session.commit()
    return view
