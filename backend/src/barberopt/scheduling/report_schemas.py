"""Public contracts for a workday report and its immutable versions."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, StrictBool

from barberopt.inventory.camouflage_procedure_schemas import (
    MoneyKopecks,
    ProcedureView,
    RewardResult,
)
from barberopt.inventory.operations_schemas import Comment, InputModel
from barberopt.scheduling.workday_inventory_schemas import WorkdaySaleFact

type ReportState = Literal["complete", "review_required"]
type CoverageState = Literal["fresh", "stale", "partial", "unavailable"]
type OrdinaryCategory = Literal["haircut", "other", "unknown"]
type ServiceCategory = Literal["haircut", "camouflage", "other", "unknown"]
type RefreshState = Literal[
    "fresh",
    "queued",
    "coalesced",
    "period_busy",
    "no_connection",
    "disabled",
    "authorization_required",
    "window_unavailable",
    "unavailable",
]
Amount = Annotated[int, Field(strict=True, ge=0, le=9_007_199_254_740_991)]
Rate = Annotated[int, Field(strict=True, ge=0, le=10_000)]
ServiceQuantity = Annotated[int, Field(strict=True, ge=1, le=1_000)]
Label = Annotated[str, Field(min_length=1, max_length=160)]
Version = Annotated[int, Field(strict=True, ge=1)]
Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
Token = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class RuleRates(InputModel):
    haircut_rate_bps: Rate
    sale_rate_bps: Rate


class ReportRuleView(RuleRates):
    version: int
    effective_at: AwareDatetime
    published_by_account_id: UUID | None
    tips_rate_bps: Literal[10_000] = 10_000
    rounding: Literal["half_up_per_line"] = "half_up_per_line"


class ReportWindow(BaseModel):
    workday_id: UUID
    branch_id: UUID
    employee_id: UUID
    timezone: str
    begins_at: AwareDatetime
    ends_at: AwareDatetime
    local_start_date: date
    local_end_date: date


class ReportRefresh(BaseModel):
    state: RefreshState
    job_id: UUID | None = None


class ObservedService(BaseModel):
    id: UUID
    visit_key: UUID
    external_service_id: str | None
    service_ordinal: int | None
    name: str
    quantity: int | None
    quoted_price_kopecks: int | None
    quoted_price_basis: Literal["unit", "line"] | None
    observed_amount_kopecks: int | None
    performed_amount_kopecks: int | None
    fulfilled: bool | None
    category: ServiceCategory
    category_source: Literal["configured_id", "camouflage_mapping", "unknown"]
    camouflage_system: Literal["american_crew", "kondor"] | None = None
    camouflage_kind: Literal["head", "beard"] | None = None
    reliable_slot: bool
    default_selected: bool


class ObservedVisit(BaseModel):
    id: UUID
    external_visit_id: str
    revision: int
    starts_at: AwareDatetime
    ends_at: AwareDatetime | None
    status: str
    status_observed: bool
    complete_composition: bool
    quoted_total_kopecks: int | None
    services: list[ObservedService]


class CoverageField(BaseModel):
    field: str
    state: str
    observed_at: AwareDatetime | None
    last_complete_at: AwareDatetime | None


class ReportSourceSnapshot(BaseModel):
    coverage: CoverageState
    connection_id: UUID | None = None
    project_id: str | None = None
    from_dikidi_date: date | None = None
    until_dikidi_date: date | None = None
    fields: list[CoverageField] = Field(default_factory=list)
    visits: list[ObservedVisit] = Field(default_factory=list)


class ServiceDecision(InputModel):
    line_id: UUID
    action: Literal[
        "include", "exclude", "match_manual", "match_camouflage", "confirm_distinct"
    ]
    reason: Comment | None = None
    quantity: ServiceQuantity | None = None
    category: OrdinaryCategory | None = None
    gross_kopecks: Amount | None = None
    target_id: UUID | None = None


class ManualService(InputModel):
    occurrence_id: UUID
    client_id: UUID
    name: Label
    category: OrdinaryCategory
    quantity: ServiceQuantity
    gross_kopecks: Amount | None


class SaleAmount(InputModel):
    sale_id: UUID
    gross_kopecks: Amount


class CamouflageDetails(InputModel):
    procedure_id: UUID
    service_price_kopecks: MoneyKopecks | None = None
    client_id: UUID | None = None


class ReportEdit(InputModel):
    base_version: Version | None = None
    services_complete: StrictBool | None = None
    tips_kopecks: Amount | None = None
    service_decisions: Annotated[list[ServiceDecision], Field(max_length=1000)] = Field(
        default_factory=list
    )
    manual_services: Annotated[list[ManualService], Field(max_length=1000)] = Field(
        default_factory=list
    )
    remove_manual_occurrence_ids: Annotated[list[UUID], Field(max_length=1000)] = Field(
        default_factory=list
    )
    sale_amounts: Annotated[list[SaleAmount], Field(max_length=1000)] = Field(
        default_factory=list
    )
    camouflage_details: Annotated[list[CamouflageDetails], Field(max_length=1000)] = (
        Field(default_factory=list)
    )


class ReportConfirmation(InputModel):
    key: Key
    preview_token: Token
    actually_confirmed: StrictBool
    edit: ReportEdit = Field(default_factory=ReportEdit)
    reason: Comment | None = None


class ReportService(BaseModel):
    occurrence_id: UUID
    client_id: UUID
    origin: Literal["manual", "dikidi"]
    actor_account_id: UUID
    name: str
    category: OrdinaryCategory
    quantity: int
    gross_kopecks: int | None
    source_line_id: UUID | None
    matched_line_id: UUID | None = None


class ReportCamouflage(BaseModel):
    procedure: ProcedureView
    client_id: UUID | None
    source_line_id: UUID | None
    report_reward: RewardResult
    amount_source: Literal["inventory_procedure", "report_confirmation"]


class ReportSale(BaseModel):
    fact: WorkdaySaleFact
    gross_kopecks: int | None
    amount_source: Literal["inventory_sale", "report_confirmation", "unknown"]


class ReportCorrection(BaseModel):
    id: UUID
    amount_kopecks: int
    state: Literal["proposed", "cancelled"]
    proposed_at: AwareDatetime
    cancelled_at: AwareDatetime | None


class ReportTotals(BaseModel):
    clients: int | None
    service_quantity_by_category: dict[ServiceCategory, int]
    services_kopecks: int | None
    sales_kopecks: int | None
    ordinary_reward_kopecks: int | None
    camouflage_reward_kopecks: int | None
    sales_reward_kopecks: int | None
    tips_kopecks: int | None
    earnings_kopecks: int | None
    known_earnings_kopecks: int | None
    barbershop_share_before_expenses_kopecks: int | None


class PossibleServiceMatch(BaseModel):
    source_line_id: UUID
    manual_occurrence_ids: list[UUID]


class WorkdayReportSnapshot(BaseModel):
    window: ReportWindow
    finance_enrolled: bool = False
    rule: ReportRuleView
    services: list[ReportService]
    camouflages: list[ReportCamouflage]
    sales: list[ReportSale]
    corrections: list[ReportCorrection]
    excluded_source_line_ids: list[UUID]
    services_complete: bool
    sales_complete: bool
    totals: ReportTotals
    review_reasons: list[str]
    stock_reconciliation_required: bool


class ReportPreview(BaseModel):
    base_version: int | None
    state: ReportState
    preview_token: str
    source: ReportSourceSnapshot
    snapshot: WorkdayReportSnapshot
    possible_service_matches: list[PossibleServiceMatch]
    unresolved_source_line_ids: list[UUID]
    sale_candidates: list[WorkdaySaleFact]
    camouflage_candidates: list[ProcedureView]


class ReportVersionView(BaseModel):
    id: UUID
    version: int
    actor_account_id: UUID
    created_at: AwareDatetime
    state: ReportState
    revision_reason: str | None
    confirmation: ReportEdit
    source: ReportSourceSnapshot
    snapshot: WorkdayReportSnapshot


class ReportView(BaseModel):
    latest: ReportVersionView | None
    draft: ReportPreview | None


class WorkdayJournalItem(BaseModel):
    id: UUID
    branch_id: UUID
    employee_id: UUID
    timezone: str
    checked_in_at: AwareDatetime
    ended_at: AwareDatetime | None
    planned_starts_at: AwareDatetime | None
    planned_ends_at: AwareDatetime | None
    badge_confirmed_at: AwareDatetime | None
    report_state: Literal["draft", "complete", "review_required"]
    report_version: int | None
    lateness_state: Literal["none", "pending", "confirmed", "cancelled"]
    late_seconds: int | None
    has_discrepancies: bool
    corrections: list[ReportCorrection]
    totals: ReportTotals | None
