"""Read the scoped CRM observation and enqueue refreshes through the existing worker."""

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from barberopt.integrations.dikidi_control.api import FRESH_AGE
from barberopt.integrations.dikidi_control.models import DikidiConnection
from barberopt.integrations.dikidi_control.queue import (
    MOSCOW,
    Mode,
    Period,
    PeriodBusy,
    enqueue,
    lock_connection,
)
from barberopt.integrations.dikidi_data.catalog import load_rules
from barberopt.integrations.dikidi_data.models import DikidiVisit
from barberopt.integrations.dikidi_data.sync import data_status, scoped_source
from barberopt.integrations.models import ExternalSource
from barberopt.inventory.camouflage_dikidi import _line_id
from barberopt.inventory.camouflage_procedure_models import (
    InventoryCamouflageServiceMap,
)
from barberopt.inventory.camouflage_procedure_schemas import DikidiProcedureRef
from barberopt.scheduling.report_schemas import (
    CoverageField,
    CoverageState,
    ObservedService,
    ObservedVisit,
    ReportRefresh,
    ReportSourceSnapshot,
    ServiceCategory,
)
from barberopt.scheduling.workday_models import Workday

_NEGATIVE = {"cancelled", "no_show", "removed"}
_REQUIRED_COVERAGE = ("local", "list", "details", "statuses", "cancellations")
_REPORT_NAMESPACE = uuid5(NAMESPACE_URL, "barberopt://scheduling/workday-dikidi/v1")


def _connection(session: Session, day: Workday) -> DikidiConnection | None:
    return session.scalar(
        select(DikidiConnection).where(
            DikidiConnection.organization_id == day.organization_id,
            DikidiConnection.branch_id == day.branch_id,
        )
    )


def _period(day: Workday) -> Period | None:
    if day.ended_at is None:
        return None
    last_instant = max(day.checked_in_at, day.ended_at - timedelta(microseconds=1))
    start = day.checked_in_at.astimezone(MOSCOW).date()
    end = last_instant.astimezone(MOSCOW).date()
    return Period(start, end) if (end - start).days < 31 else None


def _coverage(
    session: Session,
    day: Workday,
    connection: DikidiConnection,
    period: Period,
    at: datetime,
) -> tuple[CoverageState, list[CoverageField]]:
    status = data_status(
        session,
        organization_id=day.organization_id,
        branch_id=day.branch_id,
        project_id=connection.project_id,
        start_date=period.start,
        end_date=period.end,
    )["visits"]
    fields = [
        CoverageField(
            field=name,
            state=status.fields[name].state,
            observed_at=status.fields[name].observed_at,
            last_complete_at=status.fields[name].last_complete_at,
        )
        for name in _REQUIRED_COVERAGE
    ]
    if status.state == "absent":
        state = "unavailable"
    elif status.state == "partial" or any(
        item.state not in {"complete", "empty"} for item in fields
    ):
        state = "partial"
    elif all(
        item.last_complete_at is not None
        and at - FRESH_AGE["visits"] <= item.last_complete_at <= at
        and item.last_complete_at >= day.ended_at
        for item in fields
    ):
        state = "fresh"
    else:
        state = "stale"
    return state, fields


def request_report_refresh(session: Session, day: Workday) -> ReportRefresh:
    """A trusted caller scopes the day before requesting a synchronization."""
    period = _period(day)
    if period is None:
        return ReportRefresh(state="window_unavailable")
    connection = _connection(session, day)
    if (
        connection is None
        or (connection := lock_connection(session, connection.id)) is None
    ):
        return ReportRefresh(state="no_connection")
    if not connection.enabled:
        return ReportRefresh(state="disabled")
    if connection.authorization_required:
        return ReportRefresh(state="authorization_required")
    at = datetime.now(UTC)
    coverage, _ = _coverage(session, day, connection, period, at)
    if coverage == "fresh":
        return ReportRefresh(state="fresh")
    try:
        job = enqueue(session, connection, mode=Mode.EVENING, period=period, at=at)
    except PeriodBusy:
        return ReportRefresh(state="period_busy")
    return ReportRefresh(
        state="queued" if job.created else "coalesced", job_id=job.job.id
    )


def visit_key(connection_id: UUID, project_id: str, external_visit_id: str) -> UUID:
    return uuid5(
        _REPORT_NAMESPACE,
        json.dumps((str(connection_id), project_id, external_visit_id)),
    )


def _classify(
    service_id: str | None,
    rules: dict[str, str],
    mappings: dict[str, InventoryCamouflageServiceMap],
) -> tuple[ServiceCategory, str, InventoryCamouflageServiceMap | None]:
    if service_id is not None and (mapping := mappings.get(service_id)) is not None:
        return "camouflage", "camouflage_mapping", mapping
    category = rules.get("id:" + service_id) if service_id is not None else None
    if category == "haircut":
        return "haircut", "configured_id", None
    if category in {"head_camouflage", "beard_camouflage"}:
        return "camouflage", "configured_id", None
    if category is not None:
        return "other", "configured_id", None
    return "unknown", "unknown", None


def _visit(
    connection: DikidiConnection,
    visit: DikidiVisit,
    rules: dict[str, str],
    mappings: dict[str, InventoryCamouflageServiceMap],
) -> ObservedVisit:
    key = visit_key(connection.id, connection.project_id, visit.external_id)
    evidence = visit.evidence or {}
    complete = evidence.get("services_complete") is True
    verified = evidence.get("status_observed") is True
    lines = []
    observed_counts = Counter(line.get("external_id") for line in visit.services)
    aggregate_ids = {
        line.get("external_id")
        for line in visit.services
        if line.get("quantity") not in {None, 1}
    }
    ordinals: Counter[str] = Counter()
    for index, row in enumerate(visit.services):
        service_id = row.get("external_id")
        category, basis, mapping = _classify(service_id, rules, mappings)
        group_is_ambiguous = service_id in aggregate_ids and (
            observed_counts[service_id] > 1 or category == "camouflage"
        )
        reliable = complete and service_id is not None and not group_is_ambiguous
        if service_id is None:
            identifier = uuid5(key, f"unidentified:{visit.revision}:{index}")
            ordinal = None
        else:
            ordinals[service_id] += 1
            ordinal = ordinals[service_id]
            identifier = _line_id(
                connection,
                DikidiProcedureRef(
                    connection_id=connection.id,
                    external_visit_id=visit.external_id,
                    external_service_id=service_id,
                    service_ordinal=ordinal,
                ),
            )

        fulfilled = row.get("fulfilled")
        if fulfilled is None and evidence.get("services_fulfilled") is True:
            fulfilled = True
        performed = fulfilled is True and visit.status not in _NEGATIVE
        lines.append(
            ObservedService(
                id=identifier,
                visit_key=key,
                external_service_id=service_id,
                service_ordinal=ordinal,
                name=row["name"],
                quantity=row.get("quantity"),
                quoted_price_kopecks=row.get("price_minor"),
                quoted_price_basis=row.get("price_basis"),
                observed_amount_kopecks=row.get("amount_minor"),
                performed_amount_kopecks=row.get("amount_minor") if performed else None,
                fulfilled=fulfilled,
                category=category,
                category_source=basis,
                camouflage_system=mapping.system if mapping is not None else None,
                camouflage_kind=mapping.procedure_kind if mapping is not None else None,
                reliable_slot=reliable,
                default_selected=(
                    reliable
                    and category != "camouflage"
                    and verified
                    and visit.status in {"arrived", "completed"}
                    and performed
                    and row.get("quantity") is not None
                ),
            )
        )
    return ObservedVisit(
        id=key,
        external_visit_id=visit.external_id,
        revision=visit.revision,
        starts_at=visit.starts_at,
        ends_at=visit.ends_at,
        status=visit.status,
        status_observed=verified,
        complete_composition=complete,
        quoted_total_kopecks=visit.amount_minor,
        services=lines,
    )


def observed_report_source(
    session: Session, day: Workday, at: datetime, *, lock: bool = False
) -> ReportSourceSnapshot:
    connection = _connection(session, day)
    period = _period(day)
    if connection is None or period is None:
        return ReportSourceSnapshot(coverage="unavailable")
    source = scoped_source(
        session, day.organization_id, day.branch_id, connection.project_id
    )
    visits = []
    if source is not None:
        if lock:
            # Imports lock the same scoped source row before publishing observations.
            session.scalar(
                select(ExternalSource.id)
                .where(ExternalSource.id == source.id)
                .with_for_update(read=True)
            )
        rules = load_rules(session, source.id)
        table = InventoryCamouflageServiceMap
        mappings = {
            row.external_service_id: row
            for row in session.scalars(
                select(table).where(
                    table.connection_id == connection.id,
                    table.project_id == connection.project_id,
                    table.enabled.is_(True),
                )
            )
        }
        visits = [
            _visit(connection, visit, rules, mappings)
            for visit in session.scalars(
                select(DikidiVisit)
                .where(
                    DikidiVisit.source_id == source.id,
                    DikidiVisit.organization_id == day.organization_id,
                    DikidiVisit.branch_id == day.branch_id,
                    DikidiVisit.employee_id == day.employee_id,
                    day.checked_in_at <= DikidiVisit.starts_at,
                    DikidiVisit.starts_at < day.ended_at,
                )
                .order_by(DikidiVisit.starts_at, DikidiVisit.external_id)
            )
        ]
    coverage, fields = _coverage(session, day, connection, period, at)
    return ReportSourceSnapshot(
        coverage=coverage,
        connection_id=connection.id,
        project_id=connection.project_id,
        from_dikidi_date=period.start,
        until_dikidi_date=period.end,
        fields=fields,
        visits=visits,
    )
