"""Operational counts, distinct from money actually received."""

from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from barberopt.integrations.dikidi_data.catalog import category_for, load_rules
from barberopt.integrations.dikidi_data.models import DikidiVisit
from barberopt.integrations.dikidi_data.normalize import period
from barberopt.integrations.dikidi_data.sync import scoped_source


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
    source = scoped_source(session, organization_id, branch_id, project_id)
    rows = []
    rules = {}
    if source is not None:
        rows = list(
            session.scalars(
                select(DikidiVisit).where(
                    DikidiVisit.source_id == source.id,
                    DikidiVisit.employee_id == employee_id,
                    DikidiVisit.day == day,
                )
            )
        )
        rules = load_rules(session, source.id)
    attended = [visit for visit in rows if visit.status == "completed"]
    completed = [
        category_for(line["name"], line["external_id"], rules)
        for visit in attended
        for line in visit.services
    ]
    prices = [visit.amount_minor for visit in rows if visit.amount_minor is not None]
    return DayMetrics(
        employee_id=employee_id,
        day=day,
        visits=len(rows),
        completed_visits=len(attended),
        completed_services=len(completed),
        head_camouflages=completed.count("head_camouflage"),
        beard_camouflages=completed.count("beard_camouflage"),
        planned=sum(visit.status == "planned" for visit in rows),
        no_shows=sum(visit.status == "no_show" for visit in rows),
        cancellations=sum(visit.status == "cancelled" for visit in rows),
        unknown_statuses=sum(visit.status == "unknown" for visit in rows),
        quoted_cost_minor=sum(prices) if prices else None,
        priced_visits=len(prices),
    )
