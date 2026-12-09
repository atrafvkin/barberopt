"""Use the established branch memberships for workdays and their dependents."""

from uuid import UUID

from sqlalchemy import ColumnElement, select
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, Role
from barberopt.auth.policy import accessible_branch_ids
from barberopt.errors import APIError, unauthorized
from barberopt.scheduling.workday_models import (
    Workday,
    WorkdayCorrection,
    WorkdayViolation,
)


def workday_scope(account: Account) -> tuple[ColumnElement[bool], ...]:
    if account.disabled_at is not None:
        raise unauthorized()
    scope = (
        Workday.organization_id == account.organization_id,
        Workday.branch_id.in_(accessible_branch_ids(account)),
    )
    if account.role == Role.MASTER:
        return (*scope, Workday.employee_id == account.employee_id)
    return scope


def get_workday(session: Session, account: Account, workday_id: UUID) -> Workday:
    workday = session.scalar(
        select(Workday).where(Workday.id == workday_id, *workday_scope(account))
    )
    if workday is None:
        raise APIError(404, "workday_unavailable", "смена недоступна")
    return workday


def workday_violations(session: Session, workday: Workday) -> list[WorkdayViolation]:
    return list(
        session.scalars(
            select(WorkdayViolation)
            .where(
                WorkdayViolation.organization_id == workday.organization_id,
                WorkdayViolation.workday_id == workday.id,
            )
            .order_by(WorkdayViolation.kind)
        )
    )


def workday_corrections(session: Session, workday: Workday) -> list[WorkdayCorrection]:
    return list(
        session.scalars(
            select(WorkdayCorrection)
            .where(
                WorkdayCorrection.organization_id == workday.organization_id,
                WorkdayCorrection.workday_id == workday.id,
            )
            .order_by(WorkdayCorrection.proposed_at, WorkdayCorrection.id)
        )
    )
