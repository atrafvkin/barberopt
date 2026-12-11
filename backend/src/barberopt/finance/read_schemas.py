"""Read contracts for confirmed activity, the ledger and account balances."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from barberopt.scheduling.report_schemas import ReportState, ServiceCategory

type PeriodKind = Literal["day", "week", "month", "custom"]
type FinanceReportStatus = Literal[
    "not_confirmed", "review_required", "legacy_unposted", "accrual_pending", "posted"
]
type ReportStatusFilter = FinanceReportStatus | Literal["complete"]
type OperationKind = Literal[
    "accrual", "accrual_delta", "payout", "adjustment", "opening", "reversal"
]
type LoginStatus = Literal["active", "archived", "not_linked"]
type OpeningStatus = Literal["not_recorded", "recorded", "reversed"]
Offset = Annotated[int, Field(ge=0)]
Limit = Annotated[int, Field(ge=1, le=200)]


class TimeFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period: PeriodKind = "month"
    anchor_date: date | None = None
    start_date: date | None = None
    end_date: date | None = Field(
        default=None, description="включительная локальная дата для custom"
    )


class FactFilter(TimeFilter):
    branch_id: UUID | None = None
    category: ServiceCategory | None = None
    report_status: ReportStatusFilter | None = None


class DetailFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: ServiceCategory | None = None


class CardFilter(FactFilter):
    operation_kind: OperationKind | None = Field(
        default=None, description="фильтрует операции журнала в пределах периода"
    )


class OverviewFilter(CardFilter):
    employee_id: UUID | None = None


class PageFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offset: Offset = 0
    limit: Limit = 50


class MasterFilter(PageFilter):
    branch_id: UUID | None = None
    login_status: LoginStatus | None = None
    order: Literal["due_desc", "name_asc"] = "due_desc"


class EarningsFilter(FactFilter, PageFilter):
    pass


class OwnerEarningsFilter(EarningsFilter):
    employee_id: UUID | None = None


class LedgerFilter(CardFilter, PageFilter):
    order: Literal["newest", "oldest"] = "newest"


class OwnerLedgerFilter(LedgerFilter):
    employee_id: UUID | None = None


class ExportFilter(OwnerLedgerFilter):
    limit: Annotated[int, Field(ge=1, le=10_000)] = 10_000


class ReconciliationFilter(PageFilter):
    employee_id: UUID | None = None


class ReadPeriod(BaseModel):
    kind: PeriodKind
    timezone: str
    start_date: date
    end_date: date
    starts_at: AwareDatetime
    ends_before: AwareDatetime


class BalanceTotals(BaseModel):
    basis: Literal["recorded_finance_operations"] = "recorded_finance_operations"
    employee_count: int
    due_kopecks: int
    advance_kopecks: int
    overpayment_kopecks: int
    unreconciled_debit_kopecks: int


class OverpaymentView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    operation_id: UUID
    amount_kopecks: int
    kind: OperationKind
    reason: str | None


class BalanceView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    basis: Literal["recorded_finance_operations"] = "recorded_finance_operations"
    balance_kopecks: int
    due_kopecks: int
    advance_kopecks: int
    overpayment_kopecks: int
    unreconciled_debit_kopecks: int
    revision: int
    overpayments: list[OverpaymentView]
    unreconciled_debits: list[OverpaymentView]


class MasterBalance(BaseModel):
    employee_id: UUID
    name: str
    login_status: LoginStatus
    opening_status: OpeningStatus
    opening_operation_id: UUID | None
    balance: BalanceView


class Page[T](BaseModel):
    offset: int
    limit: int
    next_offset: int | None
    items: list[T]


class MasterPage(Page[MasterBalance]):
    total: int


class RewardBreakdown(BaseModel):
    ordinary_reward_kopecks: int | None = None
    camouflage_reward_kopecks: int | None = None
    sale_reward_kopecks: int | None = None
    tips_kopecks: int | None = None


class ReportAmounts(RewardBreakdown):
    services_kopecks: int | None = None
    sales_kopecks: int | None = None
    earnings_kopecks: int | None = None
    barbershop_share_before_expenses_kopecks: int | None = None


class EarningsReport(BaseModel):
    report_id: UUID
    version: int
    confirmed_at: AwareDatetime
    amounts: ReportAmounts
    known_earnings_kopecks: int | None
    review_reasons: list[str]


class ShiftEarnings(BaseModel):
    workday_id: UUID
    employee_id: UUID
    branch_id: UUID
    branch_name: str
    local_work_date: date
    checked_in_at: AwareDatetime
    ended_at: AwareDatetime | None
    category: ServiceCategory | None
    status: FinanceReportStatus
    latest_report_state: ReportState | None
    latest_report_version: int | None
    confirmed: EarningsReport | None
    preliminary: EarningsReport | None
    posted_report_id: UUID | None
    posted_report_version: int | None
    posted_earnings_kopecks: int | None
    posted_rewards: RewardBreakdown | None


class VisitCoverageCounts(BaseModel):
    known_visits: int
    services_without_visit: int
    known_visits_with_unknown_prices: int


class VisitMetrics(VisitCoverageCounts):
    identity_basis: Literal["dikidi_visit_or_manual_group_in_workday"] = (
        "dikidi_visit_or_manual_group_in_workday"
    )
    known_visits: int = Field(description="различимые визиты по подтверждённым данным")
    latest_reports: VisitCoverageCounts = Field(
        description="отдельный подсчёт по последним сохранённым версиям, включая отчёты на сверке"
    )
    priced_visits: int
    priced_visit_services_kopecks: int | None = Field(
        description="стоимость услуг в подтверждённых визитах, где известны все выбранные цены"
    )
    average_service_check_kopecks: int | None
    complete: bool


class EarningsSummary(BaseModel):
    status_counts: dict[FinanceReportStatus, int]
    confirmed_report_count: int
    posted_workday_count: int
    confirmed_amounts: ReportAmounts = Field(
        description="подтверждённая стоимость услуг и продаж без утверждения о поступлении денег"
    )
    confirmed_service_quantity: int | None
    known_services_without_price: int
    visits: VisitMetrics
    confirmed_amounts_complete: bool
    posted_earnings_kopecks: int | None
    posted_rewards: RewardBreakdown | None
    preliminary_known_earnings_kopecks: int | None


class BranchEarnings(BaseModel):
    branch_id: UUID
    branch_name: str
    summary: EarningsSummary


class LedgerActivity(BaseModel):
    operation_count: int
    registered_payouts_kopecks: int | None
    payout_reversals_kopecks: int | None
    payout_settlement_kopecks: int | None
    advance_disbursed_kopecks: int | None
    adjustments_kopecks: int | None
    adjustment_reversals_kopecks: int | None
    openings_kopecks: int | None


class PeriodEarnings(BaseModel):
    period: ReadPeriod
    branch_id: UUID | None
    category: ServiceCategory | None
    report_status: ReportStatusFilter | None
    operation_kind: OperationKind | None
    earnings: EarningsSummary
    branches: list[BranchEarnings]
    ledger_activity: LedgerActivity


class FinanceOverview(PeriodEarnings):
    employee_id: UUID | None
    all_time_balance_for_scoped_employees: BalanceTotals = Field(
        description="сумма раздельных остатков мастеров за всю историю. один счёт может входить в несколько филиалов"
    )


class MasterCard(PeriodEarnings):
    master: MasterBalance


class SelfCard(MasterCard):
    standard_periods: list[PeriodEarnings]


class LedgerEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    employee_id: UUID
    sequence: int
    kind: OperationKind
    amount_kopecks: int
    category_amount_kopecks: int | None = Field(
        default=None,
        description="часть начисления выбранной категории. исходная сумма сохранена в amount_kopecks",
    )
    effective_at: AwareDatetime
    recorded_at: AwareDatetime
    activity_at: AwareDatetime
    actor_account_id: UUID | None
    branch_id: UUID | None
    workday_id: UUID | None
    report_version: int | None
    period_starts_at: AwareDatetime | None
    period_ends_at: AwareDatetime | None
    related_operation_id: UUID | None
    violation_id: UUID | None
    reason: str | None
    ordinary_reward_kopecks: int | None
    camouflage_reward_kopecks: int | None
    sale_reward_kopecks: int | None
    tips_kopecks: int | None
    payout_total_kopecks: int | None
    payout_settlement_kopecks: int | None
    payout_advance_kopecks: int | None


class ReconciliationIssue(BaseModel):
    code: Literal[
        "missing_accrual",
        "posting_source_invalid",
        "posting_differs_from_report",
        "balance_differs_from_journal",
        "invalid_balance_projection",
        "violation_reversal_required",
    ]
    employee_id: UUID
    workday_id: UUID | None = None
    report_version: int | None = None
    operation_id: UUID | None = None


class Reconciliation(Page[ReconciliationIssue]):
    total_issues: int
    legacy_unposted: int
    review_required: int
    not_confirmed: int
    checked_postings: int
    checked_accounts: int
    current_balances: BalanceTotals | None
