"""Validation excludes raw source payloads and distinguishes unknown from empty."""

import re
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from barberopt.integrations.dikidi_data.contracts import (
    MOSCOW,
    BranchObservation,
    DayEvidence,
    EmployeeObservation,
    EmployeePrice,
    Interval,
    Observation,
    ScheduleDay,
    Section,
    ServiceLine,
    ServiceObservation,
    VisitObservation,
    normalize_visit_status,
)

MAX_PERIOD_DAYS = 62
_token = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_contact = re.compile(
    r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?<!\d)(?:\d[ ()+.-]*){10,}(?!\d)"
)


class InvalidObservation(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def text(value: str, *, limit: int = 160) -> str:
    if not isinstance(value, str):
        raise InvalidObservation("invalid_text")
    result = " ".join(value.split())
    if not result or len(result) > limit or _contact.search(result):
        raise InvalidObservation("invalid_text")
    return result


def identifier(value: str | None) -> str | None:
    if value is not None and (
        not isinstance(value, str) or not _token.fullmatch(value)
    ):
        raise InvalidObservation("invalid_identifier")
    return value


def aware(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise InvalidObservation("invalid_timestamp")
    return value.astimezone(UTC)


def period(start: date, end: date) -> None:
    if type(start) is not date or type(end) is not date:
        raise InvalidObservation("invalid_period")
    if not 0 <= (end - start).days < MAX_PERIOD_DAYS:
        raise InvalidObservation("invalid_period")


def _amount(value: int | None) -> int | None:
    if value is not None and (type(value) is not int or not 0 <= value <= 10**12):
        raise InvalidObservation("invalid_amount")
    return value


def _employee(row: EmployeeObservation) -> EmployeeObservation:
    if row.active is not None and type(row.active) is not bool:
        raise InvalidObservation("invalid_employee_status")
    return replace(
        row,
        external_id=identifier(row.external_id),
        name=text(row.name),
        category=text(row.category) if row.category else None,
        group=text(row.group) if row.group else None,
    )


def _service(row: ServiceObservation) -> ServiceObservation:
    prices: list[EmployeePrice] = []
    ids: set[str] = set()
    for item in row.employee_prices:
        employee_id = identifier(item.employee_external_id)
        price = _amount(item.price_minor)
        if employee_id is None or price is None or employee_id in ids:
            raise InvalidObservation("invalid_employee_price")
        ids.add(employee_id)
        prices.append(EmployeePrice(employee_id, price))
    if len(prices) > 200 or len(row.components) > 30:
        raise InvalidObservation("observation_too_large")
    return replace(
        row,
        external_id=identifier(row.external_id),
        name=text(row.name),
        category=text(row.category) if row.category else None,
        price_minor=_amount(row.price_minor),
        employee_prices=tuple(
            sorted(prices, key=lambda item: item.employee_external_id)
        ),
        components=tuple(text(component) for component in row.components),
    )


def _schedule(row: ScheduleDay) -> ScheduleDay:
    if (
        type(row.day) is not date
        or type(row.day_off) is not bool
        or type(row.complete) is not bool
    ):
        raise InvalidObservation("invalid_schedule_day")
    if len(row.intervals) > 30 or (row.day_off and row.intervals):
        raise InvalidObservation("invalid_schedule_day")
    intervals = tuple(
        sorted(
            (
                Interval(aware(item.starts_at), aware(item.ends_at))
                for item in row.intervals
            ),
            key=lambda item: item.starts_at,
        )
    )
    for index, item in enumerate(intervals):
        if (
            item.starts_at.astimezone(MOSCOW).date() != row.day
            or not timedelta(0) < item.ends_at - item.starts_at <= timedelta(days=1)
            or (index and intervals[index - 1].ends_at > item.starts_at)
        ):
            raise InvalidObservation("invalid_schedule_interval")
    return replace(
        row,
        employee_external_id=identifier(row.employee_external_id),
        intervals=intervals,
    )


def _optional_boolean(value: object) -> bool:
    return value is None or type(value) is bool


def _line(line: ServiceLine) -> ServiceLine:
    if (
        (
            line.quantity is not None
            and (type(line.quantity) is not int or not 1 <= line.quantity <= 1_000)
        )
        or not _optional_boolean(line.fulfilled)
        or line.price_basis not in {None, "unit", "line"}
    ):
        raise InvalidObservation("invalid_service_evidence")
    return replace(
        line,
        name=text(line.name),
        external_id=identifier(line.external_id),
        price_minor=_amount(line.price_minor),
        discount_minor=_amount(line.discount_minor),
        amount_minor=_amount(line.amount_minor),
    )


def _visit(row: VisitObservation) -> VisitObservation:
    if not isinstance(row.status, str) or not all(
        _optional_boolean(value)
        for value in (
            row.services_complete,
            row.status_observed,
            row.services_fulfilled,
        )
    ):
        raise InvalidObservation("invalid_visit_status")
    starts_at = aware(row.starts_at)
    ends_at = aware(row.ends_at) if row.ends_at is not None else None
    if ends_at is not None and not timedelta(0) < ends_at - starts_at <= timedelta(
        days=1
    ):
        raise InvalidObservation("invalid_visit_interval")
    if len(row.services) > 50:
        raise InvalidObservation("observation_too_large")
    services = tuple(_line(line) for line in row.services)
    status = normalize_visit_status(row.status)
    if row.status_observed is False or (
        status == "removed" and row.status_observed is not True
    ):
        status = "unknown"
    if row.services_fulfilled is True and any(
        line.fulfilled is False for line in services
    ):
        raise InvalidObservation("conflicting_service_evidence")
    return replace(
        row,
        external_id=identifier(row.external_id),
        employee_external_id=identifier(row.employee_external_id),
        starts_at=starts_at,
        ends_at=ends_at,
        status=status,
        services=services,
        amount_minor=_amount(row.amount_minor),
        discount_minor=_amount(row.discount_minor),
        employee_label=text(row.employee_label) if row.employee_label else None,
        reference=identifier(row.reference),
    )


def _day_evidence(value: DayEvidence) -> DayEvidence:
    if (
        type(value.day) is not date
        or type(value.scope_confirmed) is not bool
        or not all(
            _optional_boolean(flag)
            for flag in (
                value.list_complete,
                value.details_complete,
                value.statuses_complete,
                value.cancellations_covered,
            )
        )
        or (
            value.listed_count is not None
            and (
                type(value.listed_count) is not int
                or not 0 <= value.listed_count <= 10_000
            )
        )
    ):
        raise InvalidObservation("invalid_day_evidence")
    return value


def _section[T, K](
    section: Section[T], mapper: Callable[[T], T], key: Callable[[T], K | None]
) -> Section[T]:
    if section.state not in {"absent", "partial", "complete"} or (
        section.state == "absent" and (section.rows or section.evidence)
    ):
        raise InvalidObservation("invalid_section")
    if len(section.rows) > 10_000:
        raise InvalidObservation("observation_too_large")
    rows = tuple(mapper(row) for row in section.rows)
    keys = [value for row in rows if (value := key(row)) is not None]
    if len(set(keys)) != len(keys):
        raise InvalidObservation("duplicate_identifier")
    if len(section.evidence) > MAX_PERIOD_DAYS:
        raise InvalidObservation("observation_too_large")
    evidence = tuple(_day_evidence(item) for item in section.evidence)
    if len({item.day for item in evidence}) != len(evidence):
        raise InvalidObservation("duplicate_day_evidence")
    return replace(section, rows=rows, evidence=evidence)


def normalize(observation: Observation) -> Observation:
    period(observation.start_date, observation.end_date)
    if identifier(observation.project_id) is None or observation.channel not in {
        "browser",
        "excel",
    }:
        raise InvalidObservation("invalid_source")
    captured_at = aware(observation.captured_at)
    if captured_at > datetime.now(UTC) + timedelta(minutes=5):
        raise InvalidObservation("invalid_timestamp")
    schedule = _section(
        observation.schedule,
        _schedule,
        lambda row: (
            (row.employee_external_id, row.day) if row.employee_external_id else None
        ),
    )
    visits = _section(observation.visits, _visit, lambda row: row.external_id)
    employees = _section(observation.employees, _employee, lambda row: row.external_id)
    services = _section(observation.services, _service, lambda row: row.external_id)
    visit_days = tuple(row.starts_at.astimezone(MOSCOW).date() for row in visits.rows)
    file_days = observation.file_days
    if file_days is not None and (
        observation.channel != "excel"
        or visits.state != "partial"
        or not 1 <= len(file_days) <= MAX_PERIOD_DAYS
        or any(type(day) is not date for day in file_days)
        or len(set(file_days)) != len(file_days)
        or not set(visit_days).issubset(file_days)
    ):
        raise InvalidObservation("invalid_file_scope")
    days = (
        *(row.day for row in schedule.rows),
        *visit_days,
        *(file_days or ()),
        *(
            item.day
            for section in (schedule, visits, employees, services)
            for item in section.evidence
        ),
    )
    if any(not observation.start_date <= day <= observation.end_date for day in days):
        raise InvalidObservation("row_outside_scope")
    return replace(
        observation,
        captured_at=captured_at,
        branch=BranchObservation(text(observation.branch.name))
        if observation.branch
        else None,
        employees=employees,
        schedule=schedule,
        services=services,
        visits=visits,
    )
