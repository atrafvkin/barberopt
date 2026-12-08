from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from barberopt.auth.dependencies import CurrentAccount
from barberopt.auth.models import Role
from barberopt.auth.policy import accessible_branch_ids
from barberopt.db import DatabaseSession
from barberopt.scheduling.models import WorkShift

router = APIRouter()


class ShiftView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    employee_id: UUID
    branch_id: UUID
    starts_at: datetime
    ends_at: datetime


@router.get("/shifts")
def shifts(
    account: CurrentAccount,
    session: DatabaseSession,
    branch_id: UUID | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> list[ShiftView]:
    query = select(WorkShift).where(
        WorkShift.organization_id == account.organization_id,
        WorkShift.cancelled_at.is_(None),
        WorkShift.branch_id.in_(accessible_branch_ids(account)),
    )
    if account.role == Role.MASTER:
        query = query.where(WorkShift.employee_id == account.employee_id)
    if branch_id is not None:
        query = query.where(WorkShift.branch_id == branch_id)
    items = session.scalars(
        query.order_by(WorkShift.starts_at, WorkShift.id).offset(offset).limit(limit)
    )
    return [ShiftView.model_validate(item) for item in items]
