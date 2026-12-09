from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from barberopt.inventory.models import MAX_CONTAINER_CAPACITY_ML
from barberopt.inventory.operations_schemas import (
    Comment,
    MovementView,
    OperationView,
    RecentRestock,
)

CamouflageSystem = Literal["american_crew", "kondor"]
CamouflageComponent = Literal["dye", "developer"]
VolumeAction = Literal[
    "open", "procedure", "correction", "reported_empty", "legacy_reconcile"
]
MAX_OPEN_PACKAGES = 2_000
OpenQuantity = Annotated[int, Field(strict=True, gt=0, le=MAX_OPEN_PACKAGES)]
Version = Annotated[int, Field(strict=True, gt=0)]
MeasuredMl = Annotated[int, Field(strict=True, ge=0, le=MAX_CONTAINER_CAPACITY_ML)]
PresentMl = Annotated[int, Field(strict=True, gt=0, le=MAX_CONTAINER_CAPACITY_ML)]
Key = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9._:-]+$")]
Fingerprint = Annotated[
    str, Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]+$")
]


class CamouflageInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class OpenCamouflage(CamouflageInput):
    branch_id: UUID
    product_id: UUID
    quantity: OpenQuantity
    comment: Comment | None = None


class PostCamouflageOpening(CamouflageInput):
    opening: OpenCamouflage
    key: Key
    preview_token: Fingerprint
    acknowledge_recent: Annotated[bool, Field(strict=True)] = False


class CamouflageOpeningPreview(BaseModel):
    preview_token: str
    capacity_ml: int
    additional_ml: int
    movements: list[MovementView]
    recent_restock: RecentRestock | None


class CamouflageLegacyReconciliation(CamouflageInput):
    branch_id: UUID
    product_id: UUID
    expected_version: Version | None = Field(
        description="версия количества в общей зоне на начало сверки, null для неизвестного количества"
    )
    measured_remaining_ml: Annotated[
        list[PresentMl], Field(max_length=MAX_OPEN_PACKAGES)
    ]
    reason: Comment
    key: Key


class ReportCamouflageEmpty(CamouflageInput):
    expected_version: Version
    reason: Comment
    key: Key


class CorrectCamouflageVolume(ReportCamouflageEmpty):
    actual_remaining_ml: MeasuredMl = Field(
        description="измеренный объём, положительное значение восстанавливает найденную закрытую упаковку"
    )


class CamouflageShortage(BaseModel):
    product_id: UUID
    component: CamouflageComponent
    required_ml: int
    available_ml: int | None
    missing_ml: int | None
    closed_packages: int | None
    requested_open_packages: int
    code: Literal[
        "needs_reconciliation",
        "insufficient_closed_packages",
        "insufficient_volume",
        "physical_check_pending",
    ]


class CamouflagePackageView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    branch_id: UUID
    location_id: UUID
    product_id: UUID
    capacity_ml: int
    remaining_ml: int
    version: int
    opened_at: datetime
    closed_at: datetime | None
    reported_empty_at: datetime | None


class CamouflageStockView(BaseModel):
    branch_id: UUID
    product_id: UUID
    product_name: str
    system: CamouflageSystem
    component: CamouflageComponent
    capacity_ml: int
    closed_location_id: UUID
    common_location_id: UUID
    closed_packages: int | None
    open_packages: int | None
    work_version: int | None
    volume_verified: bool
    remaining_ml: int | None
    available_ml: int | None
    packages: list[CamouflagePackageView]


class CamouflageVolumeView(BaseModel):
    operation_id: UUID
    position: int
    branch_id: UUID
    product_id: UUID
    location_id: UUID
    package_id: UUID
    capacity_ml: int
    action: VolumeAction
    delta_ml: int
    remaining_before_ml: int | None
    remaining_after_ml: int
    actor_account_id: UUID
    actor_employee_id: UUID | None
    occurred_at: datetime
    reason: str | None


class CamouflageOperationView(BaseModel):
    operation: OperationView
    volume_events: list[CamouflageVolumeView]
