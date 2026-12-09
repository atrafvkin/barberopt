from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, field_validator

from barberopt.inventory.camouflage_procedure_schemas import ProcedureView
from barberopt.inventory.operations_schemas import InputModel, Sale

RequestKey = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9._:-]+$")
]
PreviewToken = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
SaleSource = Literal["automatic", "reported", "attached", "reconciled", "unlinked"]


class WorkdaySaleInput(InputModel):
    sale: Sale
    occurred_at: AwareDatetime | None = Field(
        default=None,
        description="фактическое время, если известно. null оставляет время неизвестным",
    )

    @field_validator("occurred_at")
    @classmethod
    def normalize_time(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None


class WorkdaySaleShortageInput(WorkdaySaleInput):
    key: RequestKey


class WorkdaySaleConfirmation(WorkdaySaleShortageInput):
    preview_token: PreviewToken


class WorkdaySaleResolution(InputModel):
    key: RequestKey
    preview_token: PreviewToken


class WorkdaySaleFact(BaseModel):
    id: UUID
    operation_id: UUID | None
    branch_id: UUID
    employee_id: UUID
    actor_account_id: UUID
    product_id: UUID
    quantity: int
    gross_kopecks: int | None
    suggested_unit_price_kopecks: int | None
    occurred_at: AwareDatetime | None
    recorded_at: AwareDatetime
    source: SaleSource
    status: Literal["posted", "reconciliation_required"]


class WorkdayStockSnapshot(BaseModel):
    sales: list[WorkdaySaleFact]
    camouflages: list[ProcedureView]
    sale_candidates: list[WorkdaySaleFact]
    camouflage_candidates: list[ProcedureView]
