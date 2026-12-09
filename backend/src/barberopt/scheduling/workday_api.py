from uuid import UUID

from fastapi import APIRouter
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from barberopt.auth.dependencies import CurrentAccount
from barberopt.db import DatabaseSession
from barberopt.errors import APIError
from barberopt.inventory.access import lock_inventory
from barberopt.scheduling import workday as attendance
from barberopt.scheduling.report_dikidi import request_report_refresh
from barberopt.scheduling.report_schemas import ReportRefresh
from barberopt.scheduling.workday_access import (
    get_workday,
    workday_corrections,
    workday_violations,
)
from barberopt.scheduling.workday_models import Workday
from barberopt.scheduling.workday_schemas import (
    CheckIn,
    CorrectionView,
    PickChair,
    ResolvePlan,
    ReviewViolation,
    ViolationKind,
    ViolationView,
    WorkdayView,
)

router = APIRouter(prefix="/workdays", tags=["workdays and attendance"])


class FinishView(WorkdayView):
    report_refresh: ReportRefresh | None = None


def _view(session: Session, workday: Workday) -> WorkdayView:
    view = WorkdayView.model_validate(workday)
    view.status = "active" if workday.ended_at is None else "ended"
    view.plan_status = "known" if workday.work_shift_id is not None else "unresolved"
    view.preferred_chair_id = attendance.preferred_chair_id(session, workday)
    view.badge_reminder = (
        workday.ended_at is None and workday.badge_confirmed_at is None
    )
    view.violations = [
        ViolationView.model_validate(violation)
        for violation in workday_violations(session, workday)
    ]
    view.corrections = [
        CorrectionView.model_validate(correction)
        for correction in workday_corrections(session, workday)
    ]
    return view


@router.post("/check-in", summary="зафиксировать фактический приход мастера")
def check_in(
    payload: CheckIn, account: CurrentAccount, session: DatabaseSession
) -> WorkdayView:
    workday = attendance.check_in(session, account, payload)
    view = _view(session, workday)
    session.commit()
    return view


@router.get("/{workday_id}", summary="состояние фактической смены и история сверки")
def detail(
    workday_id: UUID, account: CurrentAccount, session: DatabaseSession
) -> WorkdayView:
    return _view(session, get_workday(session, account, workday_id))


@router.put("/{workday_id}/chair", summary="выбрать рабочее кресло в филиале смены")
def pick_chair(
    workday_id: UUID,
    payload: PickChair,
    account: CurrentAccount,
    session: DatabaseSession,
) -> WorkdayView:
    workday = attendance.pick_chair(session, account, workday_id, payload.chair_id)
    view = _view(session, workday)
    session.commit()
    return view


@router.post("/{workday_id}/badge", summary="подтвердить бейдж самим мастером")
def confirm_badge(
    workday_id: UUID, account: CurrentAccount, session: DatabaseSession
) -> WorkdayView:
    workday = attendance.confirm_badge(session, account, workday_id)
    view = _view(session, workday)
    session.commit()
    return view


@router.post("/{workday_id}/finish", summary="зафиксировать окончание работы")
def finish(
    workday_id: UUID, account: CurrentAccount, session: DatabaseSession
) -> FinishView:
    workday, first = attendance.finish_workday(session, account, workday_id)
    view = FinishView(**_view(session, workday).model_dump())
    session.commit()
    if first:
        # Persist the actual end even if the integration queue is unavailable.
        try:
            with session.begin():
                lock_inventory(session, view.organization_id)
                scoped = get_workday(session, account, view.id)
                view.report_refresh = request_report_refresh(session, scoped)
        except (APIError, SQLAlchemyError):
            view.report_refresh = ReportRefresh(state="unavailable")
    return view


@router.post("/{workday_id}/plan/review", summary="сверить неизвестный план смены")
def resolve_plan(
    workday_id: UUID,
    payload: ResolvePlan,
    account: CurrentAccount,
    session: DatabaseSession,
) -> WorkdayView:
    workday = attendance.resolve_plan(session, account, workday_id, payload)
    view = _view(session, workday)
    session.commit()
    return view


@router.post(
    "/{workday_id}/violations/{kind}/review",
    summary="подтвердить или отменить нарушение",
)
def review_violation(
    workday_id: UUID,
    kind: ViolationKind,
    payload: ReviewViolation,
    account: CurrentAccount,
    session: DatabaseSession,
) -> WorkdayView:
    workday = attendance.review_violation(session, account, workday_id, kind, payload)
    view = _view(session, workday)
    session.commit()
    return view
