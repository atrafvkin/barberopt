"""Operational counts, distinct from money received and independent by evidence."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from barberopt.integrations.dikidi_data.catalog import (
    catalog_categories,
    classify_service,
    load_rules,
)
from barberopt.integrations.dikidi_data.evidence import FieldStatus
from barberopt.integrations.dikidi_data.models import DikidiRun, DikidiVisit
from barberopt.integrations.dikidi_data.normalize import period
from barberopt.integrations.dikidi_data.sync import data_status, scoped_source


@dataclass(frozen=True, slots=True)
class Measure:
    value: int | None
    known_minimum: int | None
    quality: Literal["unknown", "lower_bound", "complete"]
    as_of: datetime | None
    channels: tuple[str, ...]
    basis: str


@dataclass(frozen=True, slots=True)
class DayMetrics:
    employee_id: UUID
    day: date
    visits: int
    completed_visits: int
    completed_services: int
    head_camouflages: int
    beard_camouflages: int
    planned: int
    no_shows: int
    cancellations: int
    unknown_statuses: int
    quoted_cost_minor: int | None
    priced_visits: int
    confirmed_bookings: int
    arrived: int
    confirmed_cost_minor: int | None
    unmapped_services: int
    removed: int
    measures: dict[str, Measure]


def _verified(row: DikidiVisit) -> bool:
    return (row.evidence or {}).get("status_observed") is True


def _quality(field: FieldStatus) -> bool:
    return field.state in {"complete", "empty"}


def _origin(
    rows: list[DikidiVisit], field: str
) -> tuple[datetime | None, tuple[str, ...]]:
    channels = set()
    timestamps = []
    for row in rows:
        source = (row.evidence or {}).get("origins", {}).get(field)
        if source is not None:
            channels.add(source["channel"])
            timestamps.append(datetime.fromisoformat(source["observed_at"]))
        elif row.evidence is None:
            channels.add(row.channel)
            timestamps.append(row.observed_at)
    return min(timestamps, default=None), tuple(sorted(channels))


def _measure(
    observed: int | None,
    exact: bool,
    visible: FieldStatus,
    rows: list[DikidiVisit],
    origin: str,
    basis: str,
    journal_channel: str | None,
) -> Measure:
    stamp, channels = _origin(rows, origin)
    if not channels and journal_channel:
        channels = (journal_channel,)
    if exact:
        return Measure(
            observed,
            observed,
            "complete",
            stamp or visible.observed_at,
            channels,
            basis,
        )
    if observed is not None and observed > 0:
        return Measure(
            None, observed, "lower_bound", stamp or visible.observed_at, channels, basis
        )
    return Measure(None, None, "unknown", stamp or visible.observed_at, channels, basis)


def _fulfilled(row: DikidiVisit, line: dict) -> bool:
    return line.get("fulfilled") is True or (
        line.get("fulfilled") is None
        and (row.evidence or {}).get("services_fulfilled") is True
    )


def _negative_visit(row: DikidiVisit) -> bool:
    return row.status in {"cancelled", "removed", "no_show"}


def _performance_settled(row: DikidiVisit) -> bool:
    if _negative_visit(row) and _verified(row):
        return True
    evidence = row.evidence or {}
    return evidence.get("services_complete") is True and all(
        type(line.get("fulfilled")) is bool
        or evidence.get("services_fulfilled") is True
        for line in row.services
    )


def daily_metrics(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    project_id: str,
    employee_id: UUID,
    day: date,
) -> DayMetrics:
    period(day, day)
    scope = {
        "organization_id": organization_id,
        "branch_id": branch_id,
        "project_id": project_id,
    }
    source = scoped_source(session, **scope)
    journal = data_status(session, **scope, start_date=day, end_date=day)["visits"]
    proof = journal.fields
    rows = []
    rules = {}
    catalog = {}
    journal_channel = None
    if source is not None:
        rows = list(
            session.scalars(
                select(DikidiVisit).where(
                    DikidiVisit.source_id == source.id,
                    DikidiVisit.organization_id == organization_id,
                    DikidiVisit.branch_id == branch_id,
                    DikidiVisit.employee_id == employee_id,
                    DikidiVisit.day == day,
                )
            )
        )
        rules = load_rules(session, source.id)
        catalog = catalog_categories(session, source.id, organization_id)
        if proof["list"].observed_at:
            journal_channel = session.scalar(
                select(DikidiRun.channel)
                .where(
                    DikidiRun.source_id == source.id,
                    DikidiRun.captured_at == proof["list"].observed_at,
                )
                .limit(1)
            )

    active = [row for row in rows if row.status != "removed"]
    arrivals = [
        row
        for row in active
        if row.status == "completed" or (row.status == "arrived" and _verified(row))
    ]
    statuses = {
        "planned": [row for row in active if row.status == "planned"],
        "confirmed_bookings": [
            row for row in active if row.status == "confirmed" and _verified(row)
        ],
        "no_shows": [row for row in active if row.status == "no_show"],
        "cancellations": [row for row in active if row.status == "cancelled"],
        "unknown_statuses": [
            row
            for row in active
            if row.status == "unknown"
            or (row.status in {"arrived", "confirmed"} and not _verified(row))
        ],
        "arrived": arrivals,
        "removed": [row for row in rows if row.status == "removed"],
    }
    priced = [row for row in active if row.amount_minor is not None]
    performed = [
        (row, line)
        for row in active
        if not _negative_visit(row)
        for line in row.services
        if _fulfilled(row, line)
    ]
    identified = [
        classify_service(line["name"], line.get("external_id"), rules, catalog)
        for _, line in performed
    ]
    unmapped = sum(
        classify_service(line["name"], line.get("external_id"), rules, catalog)[0]
        is None
        for row in active
        for line in row.services
    )
    service_count = sum(line.get("quantity") or 1 for _, line in performed)
    head_count = sum(
        line.get("quantity") or 1
        for (_, line), (category, _) in zip(performed, identified, strict=True)
        if category == "head_camouflage"
    )
    beard_count = sum(
        line.get("quantity") or 1
        for (_, line), (category, _) in zip(performed, identified, strict=True)
        if category == "beard_camouflage"
    )
    priced_lines = [
        (row, line["amount_minor"])
        for row, line in performed
        if line.get("amount_minor") is not None
    ]
    quote = sum(row.amount_minor for row in priced) if priced else None
    confirmed = sum(amount for _, amount in priced_lines) if priced_lines else None
    complete_list = _quality(proof["list"]) and _quality(proof["local"])
    complete_status = (
        complete_list
        and _quality(proof["statuses"])
        and all(_verified(row) for row in active)
    )
    complete_all = complete_list and _quality(proof["cancellations"])
    complete_performance = (
        complete_list
        and _quality(proof["details"])
        and all(_performance_settled(row) for row in active)
    )
    complete_quantity = complete_performance and all(
        line.get("quantity") is not None for _, line in performed
    )
    complete_categories = complete_quantity and all(
        category is not None and basis != "recognized_label"
        for category, basis in identified
    )
    complete_quote = complete_all and len(active) == len(priced)
    complete_confirmed = complete_performance and len(priced_lines) == len(performed)

    def measure(observed, exact, dimension, items, origin, basis):
        return _measure(
            observed, exact, proof[dimension], items, origin, basis, journal_channel
        )

    measures = {
        name: measure(
            len(items),
            complete_status
            and (name not in {"cancellations", "removed"} or complete_all),
            "statuses",
            items,
            "status",
            "observed_visit_status",
        )
        for name, items in statuses.items()
    }
    measures["completed_visits"] = measures["arrived"]
    measures.update(
        visits=measure(
            len(active), complete_all, "list", active, "time", "scoped_booking_list"
        ),
        quoted_cost_minor=measure(
            quote if quote is not None or not complete_quote else 0,
            complete_quote,
            "list",
            priced,
            "amount_minor",
            "quoted_booking_cost",
        ),
        completed_services=measure(
            service_count,
            complete_quantity,
            "details",
            [row for row, _ in performed],
            "fulfillment",
            "explicit_service_fulfillment",
        ),
        head_camouflages=measure(
            head_count,
            complete_categories,
            "details",
            [row for row, _ in performed],
            "fulfillment",
            "fulfilled_service_category",
        ),
        beard_camouflages=measure(
            beard_count,
            complete_categories,
            "details",
            [row for row, _ in performed],
            "fulfillment",
            "fulfilled_service_category",
        ),
        confirmed_cost_minor=measure(
            confirmed if confirmed is not None or not complete_confirmed else 0,
            complete_confirmed,
            "details",
            [row for row, _ in priced_lines],
            "confirmed_cost",
            "explicit_fulfilled_line_cost",
        ),
        unmapped_services=measure(
            unmapped,
            complete_list and _quality(proof["details"]),
            "details",
            active,
            "services",
            "unmapped_service_lines",
        ),
    )
    return DayMetrics(
        employee_id=employee_id,
        day=day,
        visits=len(active),
        completed_visits=len(arrivals),
        completed_services=service_count,
        head_camouflages=head_count,
        beard_camouflages=beard_count,
        planned=len(statuses["planned"]),
        no_shows=len(statuses["no_shows"]),
        cancellations=len(statuses["cancellations"]),
        unknown_statuses=len(statuses["unknown_statuses"]),
        quoted_cost_minor=quote,
        priced_visits=len(priced),
        confirmed_bookings=len(statuses["confirmed_bookings"]),
        arrived=len(arrivals),
        confirmed_cost_minor=confirmed,
        unmapped_services=unmapped,
        removed=len(statuses["removed"]),
        measures=measures,
    )
