"""Structured scope and field evidence; absent claims never imply checked zero."""

from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime

from barberopt.integrations.dikidi_data.contracts import (
    MOSCOW,
    Channel,
    Observation,
    Quality,
    ServiceLine,
    VisitObservation,
)
from barberopt.integrations.dikidi_data.models import DikidiVisit

SECTIONS = ("employees", "schedule", "services", "visits")
FIELD_NAMES = {
    "employees": ("list", "details"),
    "schedule": ("list", "details"),
    "services": ("list", "details"),
    "visits": ("list", "local", "details", "statuses", "cancellations"),
}


@dataclass(frozen=True, slots=True)
class FieldStatus:
    state: Quality
    observed_at: datetime | None
    last_complete_at: datetime | None
    covered_days: int
    requested_days: int


def dates(start: date, end: date) -> tuple[date, ...]:
    return tuple(
        date.fromordinal(number)
        for number in range(start.toordinal(), end.toordinal() + 1)
    )


def summarize(
    requested: tuple[date, ...],
    recent: dict[date, tuple[Quality, datetime]],
    covered: dict[date, datetime],
) -> FieldStatus:
    states = {state for state, _ in recent.values()}
    if not states:
        result = "absent"
    elif "partial" in states or set(recent) != set(requested):
        result = "partial"
    elif states == {"empty"}:
        result = "empty"
    else:
        result = "complete"
    return FieldStatus(
        state=result,
        observed_at=max((stamp for _, stamp in recent.values()), default=None),
        last_complete_at=min(covered.values())
        if set(covered) == set(requested)
        else None,
        covered_days=len(covered),
        requested_days=len(requested),
    )


def coverage_payload(
    observation: Observation, blocked_days: dict[str, set[date]]
) -> dict:
    by_day: dict[str, dict[str, dict]] = {}
    requested = dates(observation.start_date, observation.end_date)
    for name in SECTIONS:
        section = getattr(observation, name)
        if section.state == "absent":
            continue
        evidence = {item.day: item for item in section.evidence}
        by_day[name] = {}
        selected = observation.file_days if name == "visits" else None
        for day in selected or requested:
            proof = evidence.get(day)
            if name == "schedule":
                rows = [row for row in section.rows if row.day == day]
            elif name == "visits":
                rows = [
                    row
                    for row in section.rows
                    if row.starts_at.astimezone(MOSCOW).date() == day
                ]
            else:
                rows = section.rows

            # A confirmed selector is distinct from verified cardinality. A calendar
            # that omits cancellations can still prove its own visible list.
            scope = proof is not None and proof.scope_confirmed
            complete = (
                scope
                and proof.list_complete is True
                and proof.listed_count == len(rows)
            )
            checked_state = "complete" if rows else "empty"
            blocked = blocked_days.get(name, set())
            local = complete and (
                day not in blocked if name in {"visits", "schedule"} else not blocked
            )
            fields = {
                "list": checked_state if complete else "partial",
                "details": checked_state
                if local and (not rows or proof.details_complete is True)
                else "partial",
            }
            if name == "schedule" and not all(
                row.complete and (row.day_off or row.intervals) for row in rows
            ):
                fields["details"] = "partial"
            if name == "visits":
                fields["local"] = checked_state if local else "partial"
                fields["statuses"] = (
                    checked_state
                    if (
                        local
                        and (not rows or proof.statuses_complete is True)
                        and all(
                            row.status_observed is True and row.status != "unknown"
                            for row in rows
                        )
                    )
                    else "partial"
                )
                fields["cancellations"] = (
                    checked_state
                    if (local and proof.cancellations_covered is True)
                    else "partial"
                )
                if not all(row.services_complete is True for row in rows):
                    fields["details"] = "partial"
            by_day[name][day.isoformat()] = {
                "scope_confirmed": proof.scope_confirmed if proof else None,
                "listed_count": proof.listed_count if proof else None,
                "fields": fields,
            }
    return by_day


def _line_key(line: dict) -> tuple[str, str]:
    external_id = line.get("external_id")
    return ("id", external_id) if external_id else ("label", line["name"].casefold())


def _merge_lines(
    previous: list[dict], incoming: tuple[ServiceLine, ...], performed: bool | None
) -> list[dict]:
    fresh = [asdict(line) for line in incoming]
    before = Counter(_line_key(line) for line in previous)
    after = Counter(_line_key(line) for line in fresh)
    eligible = {
        _line_key(line): line
        for line in previous
        if before[_line_key(line)] == after[_line_key(line)] == 1
    }
    for detail in fresh:
        prior = eligible.get(_line_key(detail), {})
        for key in (
            "quantity",
            "fulfilled",
            "price_minor",
            "discount_minor",
            "amount_minor",
        ):
            if detail[key] is None:
                detail[key] = prior.get(key)
        if detail["price_basis"] is None:
            detail["price_basis"] = (
                prior.get("price_basis")
                if detail["price_minor"] == prior.get("price_minor")
                else None
            )
        if performed is True:
            detail["fulfilled"] = True
    return fresh


def visit_changes(
    row: VisitObservation,
    stored: DikidiVisit | None,
    *,
    channel: Channel,
    observed_at: datetime,
    legacy_complete: bool,
) -> tuple[dict, dict, bool]:
    """Merge fields without freshening a value that the source omitted."""
    previous = stored.evidence or {} if stored is not None else {}
    evidence = {**previous}
    origins = {**previous.get("origins", {})}
    if stored is not None and stored.evidence is None:
        legacy = {
            "channel": stored.channel,
            "observed_at": stored.observed_at.isoformat(),
        }
        for name, known in (
            ("time", True),
            ("status", stored.status != "unknown"),
            ("services", bool(stored.services)),
            ("amount_minor", stored.amount_minor is not None),
            ("discount_minor", stored.discount_minor is not None),
        ):
            if known:
                origins[name] = legacy
    provenance = {"channel": channel, "observed_at": observed_at.isoformat()}
    origins["time"] = provenance
    prior_lines = stored.services if stored is not None else []
    values: dict = {}
    insufficient_status = False

    accepted_status = row.status != "unknown"
    if (
        stored is not None
        and accepted_status
        and previous.get("status_observed") is True
        and row.status_observed is not True
    ):
        insufficient_status = row.status != stored.status
        accepted_status = False
    values["status"] = (
        row.status if accepted_status or stored is None else stored.status
    )
    if accepted_status:
        evidence["status_observed"] = row.status_observed
        origins["status"] = provenance

    full_lines = (
        row.services_complete if row.services_complete is not None else legacy_complete
    )
    same_layout = len(prior_lines) == len(row.services) and all(
        _line_key(prior) == _line_key(asdict(line))
        for prior, line in zip(prior_lines, row.services, strict=True)
    )
    accept_lines = row.services_complete is True or (
        bool(row.services) and (full_lines or not prior_lines or same_layout)
    )
    values["services"] = (
        _merge_lines(prior_lines, row.services, row.services_fulfilled)
        if accept_lines
        else prior_lines
    )
    if accept_lines:
        origins["services"] = provenance
        if row.services_complete is not None and (
            row.services_complete or not same_layout
        ):
            evidence["services_complete"] = row.services_complete
        if not same_layout:
            # Previously confirmed performance described the previous composition.
            evidence["services_fulfilled"] = None
        if row.services_fulfilled is not None:
            evidence["services_fulfilled"] = row.services_fulfilled
        if row.services_fulfilled is True or any(
            line.fulfilled is not None for line in row.services
        ):
            origins["fulfillment"] = provenance
        if any(line.amount_minor is not None for line in row.services):
            origins["confirmed_cost"] = provenance

    for key in ("amount_minor", "discount_minor"):
        observed = getattr(row, key)
        values[key] = (
            observed if observed is not None or stored is None else getattr(stored, key)
        )
        if observed is not None:
            origins[key] = provenance
    evidence["origins"] = origins
    return values, evidence, insufficient_status


def material_evidence(evidence: dict | None) -> tuple:
    data = evidence or {}
    return tuple(
        data.get(key)
        for key in ("status_observed", "services_complete", "services_fulfilled")
    )
