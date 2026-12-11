from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from barberopt.finance.balances import FinanceBalance
from barberopt.finance.models import MAX_FINANCE_AMOUNT

type OperationKind = Literal[
    "accrual", "accrual_delta", "payout", "adjustment", "opening", "reversal"
]
type PayoutMode = Literal["payout", "advance"]
type PositiveAmount = Annotated[int, Field(strict=True, gt=0, le=MAX_FINANCE_AMOUNT)]
type NonnegativeAmount = Annotated[int, Field(strict=True, ge=0, le=MAX_FINANCE_AMOUNT)]
type SignedAmount = Annotated[
    int, Field(strict=True, ge=-MAX_FINANCE_AMOUNT, le=MAX_FINANCE_AMOUNT)
]
type Reason = Annotated[str, Field(min_length=1, max_length=500, pattern=r"^[^\x00]+$")]
type RequestKey = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
type PreviewToken = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class EventInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    effective_at: AwareDatetime | None = None

    @field_validator("effective_at")
    @classmethod
    def normalize_time(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None


class PayoutInput(EventInput):
    amount_kopecks: PositiveAmount
    comment: Reason | None = None


class PostPayout(PayoutInput):
    key: RequestKey
    preview_token: PreviewToken
    confirmed_advance_kopecks: NonnegativeAmount | None = None


class AdjustmentInput(EventInput):
    key: RequestKey
    reason: Reason
    amount_kopecks: SignedAmount
    violation_id: UUID | None = None


class OpeningInput(EventInput):
    key: RequestKey
    reason: Reason
    balance_kopecks: SignedAmount


class ReverseInput(EventInput):
    key: RequestKey
    reason: Reason


class PayoutPreview(BaseModel):
    preview_token: str
    payout_total_kopecks: int
    payout_settlement_kopecks: int
    payout_advance_kopecks: int
    balance: FinanceBalance
    projected_balance: FinanceBalance


class FinanceOperationView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    employee_id: UUID
    sequence: int
    kind: OperationKind
    amount_kopecks: int
    effective_at: datetime
    recorded_at: datetime
    actor_account_id: UUID
    reason: str | None
    branch_id: UUID | None
    workday_id: UUID | None
    report_version: int | None
    period_starts_at: datetime | None
    period_ends_at: datetime | None
    violation_id: UUID | None
    related_operation_id: UUID | None
    ordinary_reward_kopecks: int | None
    camouflage_reward_kopecks: int | None
    sale_reward_kopecks: int | None
    tips_kopecks: int | None
    payout_total_kopecks: int | None
    payout_settlement_kopecks: int | None
    payout_advance_kopecks: int | None
