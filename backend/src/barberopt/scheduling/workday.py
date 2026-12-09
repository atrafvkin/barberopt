"""Record attendance and review its evidence without changing the schedule or stock."""

from datetime import UTC, datetime, time, timedelta
from math import ceil
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, Role
from barberopt.auth.policy import accessible_branch_ids
from barberopt.errors import APIError, unauthorized
from barberopt.inventory.access import lock_inventory
from barberopt.inventory.models import InventoryChairPreference, InventoryLocation
from barberopt.organizations.models import Branch, Organization
from barberopt.scheduling.models import WorkShift
from barberopt.scheduling.workday_access import get_workday
from barberopt.scheduling.workday_models import (
    LATE_PROPOSAL_KOPECKS,
    Workday,
    WorkdayCheckinRequest,
    WorkdayCorrection,
    WorkdayViolation,
)
from barberopt.scheduling.workday_schemas import (
    CheckIn,
    ResolvePlan,
    ReviewViolation,
    ViolationKind,
)


def utc_now() -> datetime:
    return datetime.now(UTC)


def _require_role(account: Account, *roles: Role) -> None:
    if account.disabled_at is not None:
        raise unauthorized()
    if account.role not in roles or (
        account.role == Role.MASTER and account.employee_id is None
    ):
        raise APIError(403, "workday_forbidden", "недостаточно полномочий для отметки")


def _plan_scope(
    organization_id: UUID,
    branch_id: UUID,
    employee_id: UUID,
    checked_in_at: datetime,
    timezone: str,
) -> Select[tuple[WorkShift]]:
    zone = ZoneInfo(timezone)
    day = checked_in_at.astimezone(zone).date()
    start = datetime.combine(day, time.min, tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
    return select(WorkShift).where(
        WorkShift.organization_id == organization_id,
        WorkShift.branch_id == branch_id,
        WorkShift.employee_id == employee_id,
        WorkShift.cancelled_at.is_(None),
        WorkShift.starts_at < end,
        WorkShift.ends_at > start,
    )


def _explicit_plan(
    session: Session, scope: Select[tuple[WorkShift]], work_shift_id: UUID
) -> WorkShift:
    plan = session.scalar(scope.where(WorkShift.id == work_shift_id))
    if plan is None:
        raise APIError(
            404, "workday_plan_unavailable", "плановая смена недоступна на дату прихода"
        )
    return plan


def _automatic_plan(
    session: Session, scope: Select[tuple[WorkShift]], at: datetime
) -> WorkShift | None:
    # One interval that contains the arrival takes precedence over future intervals.
    # If timing cannot distinguish between candidates, leave the plan for review.
    candidates = session.scalars(
        scope.where(WorkShift.ends_at > at)
        .order_by((WorkShift.starts_at <= at).desc(), WorkShift.starts_at, WorkShift.id)
        .limit(2)
    ).all()
    if len(candidates) == 1 or (
        len(candidates) == 2 and candidates[0].starts_at <= at < candidates[1].starts_at
    ):
        return candidates[0]
    return None


def _snapshot_plan(
    session: Session, workday: Workday, plan: WorkShift, observed_at: datetime
) -> None:
    workday.work_shift_id = plan.id
    workday.planned_starts_at = plan.starts_at
    workday.planned_ends_at = plan.ends_at
    session.flush([workday])
    if workday.checked_in_at > plan.starts_at:
        session.add(
            WorkdayViolation(
                organization_id=workday.organization_id,
                workday_id=workday.id,
                kind="late",
                basis="work_shift_snapshot",
                observed_at=observed_at,
                late_seconds=ceil(
                    (workday.checked_in_at - plan.starts_at).total_seconds()
                ),
            )
        )


def _record_checkin_request(
    session: Session, workday: Workday, request: CheckIn
) -> Workday:
    session.add(
        WorkdayCheckinRequest(
            organization_id=workday.organization_id,
            employee_id=workday.employee_id,
            request_id=request.request_id,
            branch_id=workday.branch_id,
            workday_id=workday.id,
            requested_work_shift_id=request.work_shift_id,
        )
    )
    session.flush()
    return workday


def check_in(session: Session, account: Account, request: CheckIn) -> Workday:
    _require_role(account, Role.MASTER)
    organization_id, employee_id = account.organization_id, account.employee_id
    lock_inventory(session, organization_id)
    timezone = session.scalar(
        select(Organization.timezone)
        .join(Branch, Branch.organization_id == Organization.id)
        .where(
            Organization.id == organization_id,
            Branch.id == request.branch_id,
            Branch.id.in_(accessible_branch_ids(account)),
        )
    )
    if timezone is None:
        raise APIError(403, "branch_unavailable", "филиал недоступен")

    receipt = session.get(
        WorkdayCheckinRequest, (organization_id, employee_id, request.request_id)
    )
    if receipt is not None:
        if (receipt.branch_id, receipt.requested_work_shift_id) != (
            request.branch_id,
            request.work_shift_id,
        ):
            raise APIError(
                409,
                "workday_request_conflict",
                "этот запрос уже связан с другой отметкой",
            )
        return get_workday(session, account, receipt.workday_id)

    scoped = select(Workday).where(
        Workday.organization_id == organization_id, Workday.employee_id == employee_id
    )
    in_branch = scoped.where(Workday.branch_id == request.branch_id)
    if request.work_shift_id is not None:
        known = session.scalar(
            in_branch.where(Workday.work_shift_id == request.work_shift_id)
        )
        if known is not None:
            return _record_checkin_request(session, known, request)

    active = session.scalar(scoped.where(Workday.ended_at.is_(None)))
    if active is not None:
        if active.branch_id != request.branch_id or (
            request.work_shift_id is not None
            and request.work_shift_id != active.work_shift_id
        ):
            raise APIError(
                409, "workday_already_active", "сначала завершите текущую смену"
            )
        return _record_checkin_request(session, active, request)

    at = utc_now()
    plans = _plan_scope(organization_id, request.branch_id, employee_id, at, timezone)
    if request.work_shift_id is not None:
        plan = _explicit_plan(session, plans, request.work_shift_id)
    else:
        plan = _automatic_plan(session, plans, at)
    if plan is not None:
        known = session.scalar(in_branch.where(Workday.work_shift_id == plan.id))
        if known is not None:
            return _record_checkin_request(session, known, request)
        if (
            session.scalar(select(Workday.id).where(Workday.work_shift_id == plan.id))
            is not None
        ):
            if request.work_shift_id is not None:
                raise APIError(
                    409,
                    "workday_plan_already_used",
                    "этот план уже связан с другой сменой",
                )
            plan = None

    workday = Workday(
        id=uuid4(),
        organization_id=organization_id,
        branch_id=request.branch_id,
        employee_id=employee_id,
        checked_in_by_account_id=account.id,
        checked_in_at=at,
        timezone=timezone,
    )
    session.add(workday)
    if plan is not None:
        _snapshot_plan(session, workday, plan, at)
    else:
        session.flush([workday])
    return _record_checkin_request(session, workday, request)


def _master_workday(session: Session, account: Account, workday_id: UUID) -> Workday:
    _require_role(account, Role.MASTER)
    lock_inventory(session, account.organization_id)
    return get_workday(session, account, workday_id)


def _ensure_active(workday: Workday) -> None:
    if workday.ended_at is not None:
        raise APIError(409, "workday_ended", "работа по этой смене завершена")


def preferred_chair_id(session: Session, workday: Workday) -> UUID | None:
    return session.scalar(
        select(InventoryChairPreference.location_id)
        .join(
            InventoryLocation,
            InventoryLocation.id == InventoryChairPreference.location_id,
        )
        .where(
            InventoryChairPreference.organization_id == workday.organization_id,
            InventoryChairPreference.employee_id == workday.employee_id,
            InventoryChairPreference.branch_id == workday.branch_id,
            InventoryLocation.kind == "chair",
            InventoryLocation.archived_at.is_(None),
        )
    )


def pick_chair(
    session: Session, account: Account, workday_id: UUID, chair_id: UUID
) -> Workday:
    workday = _master_workday(session, account, workday_id)
    _ensure_active(workday)
    chair = session.scalar(
        select(InventoryLocation.id).where(
            InventoryLocation.organization_id == workday.organization_id,
            InventoryLocation.branch_id == workday.branch_id,
            InventoryLocation.id == chair_id,
            InventoryLocation.kind == "chair",
            InventoryLocation.archived_at.is_(None),
        )
    )
    if chair is None:
        raise APIError(
            404, "workday_chair_unavailable", "кресло недоступно в этом филиале"
        )
    workday.chair_id = chair
    session.flush()
    return workday


def confirm_badge(session: Session, account: Account, workday_id: UUID) -> Workday:
    workday = _master_workday(session, account, workday_id)
    if workday.badge_confirmed_at is None:
        _ensure_active(workday)
        workday.badge_confirmed_at = utc_now()
        session.flush()
    return workday


def finish_workday(
    session: Session, account: Account, workday_id: UUID
) -> tuple[Workday, bool]:
    workday = _master_workday(session, account, workday_id)
    if workday.ended_at is not None:
        return workday, False
    workday.ended_at = utc_now()
    session.flush()
    return workday, True


def _reviewable_workday(
    session: Session, account: Account, workday_id: UUID
) -> Workday:
    _require_role(account, Role.OWNER, Role.ADMIN)
    lock_inventory(session, account.organization_id)
    return get_workday(session, account, workday_id)


def resolve_plan(
    session: Session, account: Account, workday_id: UUID, request: ResolvePlan
) -> Workday:
    workday = _reviewable_workday(session, account, workday_id)
    if workday.work_shift_id is not None:
        if (
            workday.work_shift_id == request.work_shift_id
            and workday.plan_resolution_reason == request.reason
        ):
            return workday
        raise APIError(
            409, "workday_plan_already_known", "план этой смены уже сохранён"
        )
    plans = _plan_scope(
        workday.organization_id,
        workday.branch_id,
        workday.employee_id,
        workday.checked_in_at,
        workday.timezone,
    )
    plan = _explicit_plan(session, plans, request.work_shift_id)
    if (
        session.scalar(select(Workday.id).where(Workday.work_shift_id == plan.id))
        is not None
    ):
        raise APIError(
            409, "workday_plan_already_used", "этот план уже связан с другой сменой"
        )
    at = utc_now()
    _snapshot_plan(session, workday, plan, at)
    workday.plan_resolved_at = at
    workday.plan_resolved_by_account_id = account.id
    workday.plan_resolution_reason = request.reason
    session.flush()
    return workday


def review_violation(
    session: Session,
    account: Account,
    workday_id: UUID,
    kind: ViolationKind,
    request: ReviewViolation,
) -> Workday:
    workday = _reviewable_workday(session, account, workday_id)
    violation = session.scalar(
        select(WorkdayViolation).where(
            WorkdayViolation.organization_id == workday.organization_id,
            WorkdayViolation.workday_id == workday.id,
            WorkdayViolation.kind == kind,
        )
    )
    at = utc_now()
    if violation is None:
        if kind != "badge" or request.decision != "confirm":
            raise APIError(
                409, "workday_violation_unobserved", "подтверждаемого нарушения нет"
            )
        violation = WorkdayViolation(
            id=uuid4(),
            organization_id=workday.organization_id,
            workday_id=workday.id,
            kind="badge",
            basis="staff_review",
            observed_at=at,
        )
        session.add(violation)
    if request.decision == "confirm":
        if violation.cancelled_at is not None:
            raise APIError(409, "workday_violation_cancelled", "нарушение уже отменено")
        if violation.confirmed_at is None:
            violation.confirmed_at = at
            violation.confirmed_by_account_id = account.id
            violation.confirmation_reason = request.reason
            if kind == "late":
                session.add(
                    WorkdayCorrection(
                        organization_id=workday.organization_id,
                        workday_id=workday.id,
                        violation_id=violation.id,
                        amount_kopecks=LATE_PROPOSAL_KOPECKS,
                        proposed_at=at,
                        proposed_by_account_id=account.id,
                    )
                )
    elif violation.cancelled_at is None:
        violation.cancelled_at = at
        violation.cancelled_by_account_id = account.id
        violation.cancellation_reason = request.reason
        correction = session.scalar(
            select(WorkdayCorrection).where(
                WorkdayCorrection.organization_id == workday.organization_id,
                WorkdayCorrection.workday_id == workday.id,
                WorkdayCorrection.violation_id == violation.id,
            )
        )
        if correction is not None:
            correction.cancelled_at = at
            correction.cancelled_by_account_id = account.id
            correction.cancellation_reason = request.reason
    session.flush()
    return workday
