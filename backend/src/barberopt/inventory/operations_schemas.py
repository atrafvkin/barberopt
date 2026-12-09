from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from barberopt.inventory.models import (
    MAX_QUANTITY,
    MAX_RETAIL_PRICE_KOPECKS,
    normalize_label,
)

# Amounts are bounded by the PostgreSQL ledger schema. Pydantic strict validation rejects booleans,
# strings and integral-looking floating-point values in the API.
Quantity = Annotated[int, Field(strict=True, gt=0, le=MAX_QUANTITY)]
CountedQuantity = Annotated[int, Field(strict=True, ge=0, le=MAX_QUANTITY)]
Comment = Annotated[str, Field(min_length=1, max_length=500)]


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ReceiptLine(InputModel):
    product_id: UUID
    quantity: Quantity
    unit: Annotated[str, Field(min_length=1, max_length=40)]
    comment: Comment | None = None

    @field_validator("unit", mode="before")
    @classmethod
    def normalize_unit(cls, value: object) -> object:
        return normalize_label(value) if isinstance(value, str) else value


class Receipt(InputModel):
    kind: Literal["receipt"]
    branch_id: UUID
    lines: Annotated[list[ReceiptLine], Field(min_length=1, max_length=2000)]
    comment: Comment | None = None


class PlaceOperation(InputModel):
    branch_id: UUID
    location_id: UUID
    product_id: UUID
    quantity: Quantity
    comment: Comment | None = None


class Issue(PlaceOperation):
    kind: Literal["issue"]


class Replace(PlaceOperation):
    kind: Literal["replace"]


class Finish(PlaceOperation):
    kind: Literal["finish"]


class Move(InputModel):
    kind: Literal["move"]
    branch_id: UUID
    source_location_id: UUID
    destination_location_id: UUID
    product_id: UUID
    quantity: Quantity
    comment: Comment | None = None


class Transfer(InputModel):
    kind: Literal["transfer"]
    source_branch_id: UUID
    destination_branch_id: UUID
    product_id: UUID
    quantity: Quantity
    comment: Comment | None = None


class Sale(InputModel):
    kind: Literal["sale"]
    branch_id: UUID
    product_id: UUID
    quantity: Quantity
    actual_sale_total_kopecks: (
        Annotated[int, Field(strict=True, ge=0, le=MAX_RETAIL_PRICE_KOPECKS)] | None
    ) = None
    comment: Comment | None = None


class CountLine(InputModel):
    location_id: UUID
    product_id: UUID
    actual_quantity: CountedQuantity
    expected_version: Annotated[int, Field(strict=True, gt=0)] | None = Field(
        description="версия из /balances на начало подсчёта, null для неизвестного остатка",
    )


class Stocktake(InputModel):
    kind: Literal["count"]
    reason: Comment
    lines: Annotated[list[CountLine], Field(min_length=1, max_length=2000)]
    comment: Comment | None = None


OperationInput = Annotated[
    Receipt | Issue | Replace | Finish | Move | Transfer | Sale | Stocktake,
    Field(discriminator="kind"),
]

OperationKind = Literal[
    "receipt",
    "issue",
    "replace",
    "finish",
    "move",
    "transfer",
    "sale",
    "count",
    "opening",
    "camouflage_open",
    "camouflage_consume",
    "camouflage_correct",
    "camouflage_report",
    "camouflage_reconcile",
]
MovementPart = Literal[
    "receipt",
    "issue_out",
    "issue_in",
    "consume",
    "move_out",
    "move_in",
    "transfer_out",
    "transfer_in",
    "sale",
    "count",
    "opening",
]


class PostOperation(InputModel):
    operation: OperationInput
    key: Annotated[
        str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9._:-]+$")
    ]
    preview_token: Annotated[
        str, Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]+$")
    ]
    acknowledge_recent: Annotated[bool, Field(strict=True)] = False


class MovementView(BaseModel):
    position: int
    branch_id: UUID
    location_id: UUID
    product_id: UUID
    part: MovementPart
    quantity_delta: int
    quantity_before: int | None
    quantity_after: int
    difference: int | None = None
    receipt_input_quantity: int | None = None
    receipt_input_unit: str | None = None
    receipt_factor: int | None = None
    comment: str | None = None


class MovementEvent(MovementView):
    operation_id: UUID
    operation_kind: OperationKind
    occurred_at: datetime
    actor_account_id: UUID
    actor_employee_id: UUID | None
    actor_employee_name: str | None


class RecentRestock(BaseModel):
    movement: MovementEvent
    warning_minutes: int


class OperationPreview(BaseModel):
    preview_token: str
    movements: list[MovementView]
    recent_restock: RecentRestock | None
    suggested_unit_price_kopecks: int | None = None


class OperationView(BaseModel):
    id: UUID
    kind: OperationKind
    actor_account_id: UUID
    actor_employee_id: UUID | None
    seller_employee_id: UUID | None
    seller_branch_id: UUID | None
    suggested_unit_price_kopecks: int | None
    actual_sale_total_kopecks: int | None
    occurred_at: datetime
    reason: str | None
    comment: str | None
    movements: list[MovementView]


class InventoryErrorDetail(BaseModel):
    code: str
    message: str
    details: dict | None = None


class InventoryError(BaseModel):
    error: InventoryErrorDetail
