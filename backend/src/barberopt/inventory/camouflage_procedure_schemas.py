"""Contracts for explicit procedure confirmation and normative consumption."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, StrictBool, field_validator

from barberopt.inventory.camouflage_stock_schemas import (
    MAX_OPEN_PACKAGES,
    CamouflageShortage,
    CamouflageSystem,
)
from barberopt.inventory.operations_schemas import Comment, InputModel

type ProcedureKind = Literal["head", "beard"]
type RewardStatus = Literal["calculated", "unknown_price", "owner_decision"]
type PostingStatus = Literal["posted", "reconciliation_required"]

MAX_MONEY_KOPECKS = 10**12
MAX_NORM_ML = 10_000
MAX_DIKIDI_SERVICE_ORDINAL = 50
BASIS_POINTS = 10_000
MoneyKopecks = Annotated[int, Field(strict=True, ge=0, le=MAX_MONEY_KOPECKS)]
NormML = Annotated[int, Field(strict=True, ge=1, le=MAX_NORM_ML)]
RateBPS = Annotated[int, Field(strict=True, ge=0, le=BASIS_POINTS)]
OpeningQuantity = Annotated[int, Field(strict=True, ge=0, le=MAX_OPEN_PACKAGES)]
PreviewToken = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ExternalIdentifier = Annotated[
    str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
]


class RuleParameters(InputModel):
    head_dye_ml: NormML
    head_developer_ml: NormML
    beard_dye_ml: NormML
    beard_developer_ml: NormML
    fixed_deduction_kopecks: MoneyKopecks
    reward_rate_bps: RateBPS


class RuleView(RuleParameters):
    system: CamouflageSystem
    version: int
    effective_at: AwareDatetime
    published_by_account_id: UUID | None


class RewardPreviewInput(InputModel):
    system: CamouflageSystem
    procedure_kind: ProcedureKind
    service_price_kopecks: MoneyKopecks | None


class AppliedRule(BaseModel):
    system: CamouflageSystem
    procedure_kind: ProcedureKind
    version: int
    effective_at: AwareDatetime
    dye_ml: NormML
    developer_ml: NormML
    fixed_deduction_kopecks: MoneyKopecks
    reward_rate_bps: RateBPS


class RewardResult(BaseModel):
    service_price_kopecks: MoneyKopecks | None
    status: RewardStatus
    reward_kopecks: MoneyKopecks | None


class RewardPreview(BaseModel):
    rule: AppliedRule
    reward: RewardResult


class DikidiMappingInput(InputModel):
    connection_id: UUID
    external_service_id: ExternalIdentifier
    system: CamouflageSystem
    procedure_kind: ProcedureKind
    enabled: StrictBool = True


class DikidiMappingView(DikidiMappingInput):
    branch_id: UUID
    project_id: str
    updated_at: AwareDatetime


class DikidiProcedureRef(InputModel):
    connection_id: UUID
    external_service_id: ExternalIdentifier
    external_visit_id: ExternalIdentifier
    service_ordinal: Annotated[
        int,
        Field(
            strict=True,
            ge=1,
            le=MAX_DIKIDI_SERVICE_ORDINAL,
            description="номер среди наблюдаемых позиций одной услуги в визите",
        ),
    ]


class DikidiProcedureView(DikidiProcedureRef):
    line_id: UUID
    project_id: str
    visit_revision: int


class PhysicalOpening(InputModel):
    dye_packages: OpeningQuantity = 0
    developer_packages: OpeningQuantity = 0


class ProcedureInput(InputModel):
    occurrence_id: Annotated[
        UUID, Field(description="сохранённый ID фактически выполненной услуги")
    ]
    branch_id: UUID
    occurred_at: AwareDatetime
    system: CamouflageSystem
    procedure_kind: ProcedureKind
    dye_product_id: UUID
    developer_product_id: UUID
    service_price_kopecks: MoneyKopecks | None
    dikidi: DikidiProcedureRef | None = None
    opening: PhysicalOpening = Field(
        default_factory=PhysicalOpening,
        description="только упаковки, уже физически полученные мастером",
    )

    @field_validator("occurred_at")
    @classmethod
    def normalize_time(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class ProcedureConfirmation(InputModel):
    procedure: ProcedureInput
    actually_performed: Annotated[
        StrictBool, Field(description="подтверждение самим мастером")
    ]
    physical_receipt_confirmed: StrictBool = False
    preview_token: PreviewToken


class ReconciliationConfirmation(InputModel):
    opening: PhysicalOpening = Field(default_factory=PhysicalOpening)
    physical_receipt_confirmed: StrictBool = False
    preview_token: PreviewToken
    reason: Comment


class ProcedurePreview(RewardPreview):
    can_post: bool
    shortages: list[CamouflageShortage]
    preview_token: PreviewToken


class ProcedurePostingView(BaseModel):
    operation_id: UUID
    actor_account_id: UUID
    posted_at: AwareDatetime
    reason: str | None


class ProcedureView(RewardPreview):
    id: UUID
    occurrence_id: UUID
    branch_id: UUID
    employee_id: UUID
    confirmed_by_account_id: UUID
    occurred_at: AwareDatetime
    confirmed_at: AwareDatetime
    dye_product_id: UUID
    developer_product_id: UUID
    shade: str
    dikidi: DikidiProcedureView | None
    initial_opening: PhysicalOpening
    initial_shortages: list[CamouflageShortage]
    status: PostingStatus
    posting: ProcedurePostingView | None


class NormativeConsumptionRow(BaseModel):
    branch_id: UUID
    employee_id: UUID
    system: CamouflageSystem
    procedure_kind: ProcedureKind
    dye_product_id: UUID
    shade: str
    procedures: int
    normative_dye_ml: int
    normative_developer_ml: int
