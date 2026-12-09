from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

type ViolationKind = Literal["late", "badge"]
type Reason = Annotated[str, Field(min_length=1, max_length=500, pattern=r"^[^\x00]+$")]


class WorkdayInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CheckIn(WorkdayInput):
    branch_id: UUID
    request_id: UUID
    work_shift_id: UUID | None = None


class PickChair(WorkdayInput):
    chair_id: UUID


class ResolvePlan(WorkdayInput):
    work_shift_id: UUID
    reason: Reason


class ReviewViolation(WorkdayInput):
    decision: Literal["confirm", "cancel"]
    reason: Reason


class ViolationView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: ViolationKind
    status: Literal["pending", "confirmed", "cancelled"]
    basis: Literal["work_shift_snapshot", "staff_review"]
    observed_at: datetime
    late_seconds: int | None
    confirmed_at: datetime | None
    confirmed_by_account_id: UUID | None
    confirmation_reason: str | None
    cancelled_at: datetime | None
    cancelled_by_account_id: UUID | None
    cancellation_reason: str | None


class CorrectionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    violation_id: UUID
    amount_kopecks: int
    status: Literal["proposed", "cancelled"]
    proposed_at: datetime
    proposed_by_account_id: UUID
    cancelled_at: datetime | None
    cancelled_by_account_id: UUID | None
    cancellation_reason: str | None


class WorkdayView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    branch_id: UUID
    employee_id: UUID
    checked_in_by_account_id: UUID
    checked_in_at: datetime
    ended_at: datetime | None
    timezone: str
    work_shift_id: UUID | None
    status: Literal["active", "ended"] = "active"
    planned_starts_at: datetime | None
    planned_ends_at: datetime | None
    plan_resolved_at: datetime | None
    plan_resolved_by_account_id: UUID | None
    plan_resolution_reason: str | None
    chair_id: UUID | None
    badge_confirmed_at: datetime | None
    plan_status: Literal["known", "unresolved"] = "unresolved"
    preferred_chair_id: UUID | None = None
    badge_reminder: bool = False
    violations: list[ViolationView] = Field(default_factory=list)
    corrections: list[CorrectionView] = Field(default_factory=list)
