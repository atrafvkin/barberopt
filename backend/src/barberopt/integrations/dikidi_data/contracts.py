"""Transport-neutral records. Customer names and contact fields are deliberately absent."""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")

type SectionState = Literal["absent", "partial", "complete"]
type Quality = Literal["absent", "partial", "empty", "complete"]
type Channel = Literal["browser", "excel"]
type VisitStatus = Literal[
    "planned",
    "confirmed",
    "arrived",
    "completed",
    "no_show",
    "cancelled",
    "removed",
    "unknown",
]
type PriceBasis = Literal["unit", "line"]
type ServiceCategory = Literal[
    "haircut", "beard", "head_camouflage", "beard_camouflage", "combo", "other"
]


@dataclass(frozen=True, slots=True)
class DayEvidence:
    """Evidence about a single day, separate from the observed rows."""

    day: date
    scope_confirmed: bool
    list_complete: bool | None = None
    details_complete: bool | None = None
    statuses_complete: bool | None = None
    cancellations_covered: bool | None = None
    listed_count: int | None = None


@dataclass(frozen=True, slots=True)
class Section[T]:
    state: SectionState = "absent"
    rows: tuple[T, ...] = ()
    evidence: tuple[DayEvidence, ...] = ()


@dataclass(frozen=True, slots=True)
class BranchObservation:
    name: str


@dataclass(frozen=True, slots=True)
class EmployeeObservation:
    external_id: str | None
    name: str
    category: str | None = None
    group: str | None = None
    active: bool | None = None


@dataclass(frozen=True, slots=True)
class Interval:
    starts_at: datetime
    ends_at: datetime


@dataclass(frozen=True, slots=True)
class ScheduleDay:
    employee_external_id: str | None
    day: date
    intervals: tuple[Interval, ...] = ()
    day_off: bool = False
    complete: bool = True


@dataclass(frozen=True, slots=True)
class EmployeePrice:
    employee_external_id: str
    price_minor: int


@dataclass(frozen=True, slots=True)
class ServiceObservation:
    external_id: str | None
    name: str
    category: str | None = None
    price_minor: int | None = None
    employee_prices: tuple[EmployeePrice, ...] = ()
    components: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ServiceLine:
    name: str
    external_id: str | None = None
    price_minor: int | None = None
    discount_minor: int | None = None
    quantity: int | None = None
    fulfilled: bool | None = None
    price_basis: PriceBasis | None = None
    amount_minor: int | None = None


@dataclass(frozen=True, slots=True)
class VisitObservation:
    external_id: str | None
    employee_external_id: str | None
    starts_at: datetime
    ends_at: datetime | None = None
    status: VisitStatus = "unknown"
    services: tuple[ServiceLine, ...] = ()
    amount_minor: int | None = None
    discount_minor: int | None = None
    employee_label: str | None = field(default=None, repr=False)
    reference: str | None = None
    services_complete: bool | None = None
    status_observed: bool | None = None
    services_fulfilled: bool | None = None


@dataclass(frozen=True, slots=True)
class Observation:
    project_id: str
    start_date: date
    end_date: date
    channel: Channel = "browser"
    captured_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    branch: BranchObservation | None = None
    employees: Section[EmployeeObservation] = Section()
    schedule: Section[ScheduleDay] = Section()
    services: Section[ServiceObservation] = Section()
    visits: Section[VisitObservation] = Section()
    file_days: tuple[date, ...] | None = None


def normalize_visit_status(value: str) -> VisitStatus:
    return {
        "planned": "planned",
        "запланирован": "planned",
        "запланировано": "planned",
        "подтвержден": "confirmed",
        "подтверждено": "confirmed",
        "confirmed": "confirmed",
        "completed": "completed",
        "arrived": "arrived",
        "пришел": "arrived",
        "no_show": "no_show",
        "не пришел": "no_show",
        "cancelled": "cancelled",
        "отменен": "cancelled",
        "отменено": "cancelled",
        "removed": "removed",
        "удален": "removed",
        "удалено": "removed",
    }.get(value.strip().casefold().replace("ё", "е"), "unknown")
