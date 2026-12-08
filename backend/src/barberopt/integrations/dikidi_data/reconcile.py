"""Shared read-only Excel decisions, evaluated again under the source lock on import."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from barberopt.integrations.dikidi_data.contracts import (
    MOSCOW,
    Observation,
    VisitObservation,
)
from barberopt.integrations.dikidi_data.models import DikidiVisit
from barberopt.integrations.models import ExternalIdentity, ExternalSource

type Action = Literal["matched", "held", "conflict", "create", "update"]

_CELL_REFERENCE = re.compile(r"r[1-9][0-9]{0,3}-c[1-9][0-9]{0,2}")


@dataclass(frozen=True, slots=True)
class Decision:
    action: Action
    reason: str


@dataclass(frozen=True, slots=True)
class PreviewItem:
    row: str
    decision: Action
    reason: str


@dataclass(frozen=True, slots=True)
class ImportPreview:
    candidates: int
    matched: int
    held: int
    conflicts: int
    would_create: int
    would_update: int
    reasons: dict[str, int]
    items: tuple[PreviewItem, ...]
    covered_days: int | None
    missing_days: int | None


def employee_ids(session: Session, source: ExternalSource) -> dict[str, UUID]:
    return dict(
        session.execute(
            select(ExternalIdentity.external_id, ExternalIdentity.internal_id).where(
                ExternalIdentity.source_id == source.id,
                ExternalIdentity.kind == "employee",
            )
        ).all()
    )


def _same_line(left, right: dict) -> bool:
    # IDs win when present. A missing ID and a label are read-only corroboration
    # within an appointment, never a service identity or a new appointment key.
    external = right.get("external_id")
    if left.external_id and external and left.external_id != external:
        return False
    if left.name.casefold() != right["name"].casefold():
        return False
    return all(
        getattr(left, field) is None or getattr(left, field) == right.get(field)
        for field in ("price_minor", "discount_minor", "amount_minor", "quantity")
    )


def _same_lines(row: VisitObservation, stored: DikidiVisit) -> bool:
    if len(row.services) != len(stored.services):
        return False
    return all(
        _same_line(left, right)
        for left, right in zip(row.services, stored.services, strict=True)
    )


def _same_observed_fields(
    row: VisitObservation, employee_id: UUID, stored: DikidiVisit
) -> bool:
    return (
        stored.employee_id == employee_id
        and stored.starts_at == row.starts_at
        and (row.ends_at is None or stored.ends_at == row.ends_at)
        and (row.status == "unknown" or stored.status == row.status)
        and (row.amount_minor is None or stored.amount_minor == row.amount_minor)
        and (row.discount_minor is None or stored.discount_minor == row.discount_minor)
        and (not row.services or _same_lines(row, stored))
    )


def _known_candidate(
    session: Session, source: ExternalSource, row: VisitObservation, employee_id: UUID
) -> Decision:
    if row.ends_at is None or row.amount_minor is None or not row.services:
        return Decision("held", "visit_id_missing")
    rows = session.scalars(
        select(DikidiVisit).where(
            DikidiVisit.source_id == source.id,
            DikidiVisit.organization_id == source.organization_id,
            DikidiVisit.branch_id == source.branch_id,
            DikidiVisit.employee_id == employee_id,
            DikidiVisit.starts_at == row.starts_at,
            DikidiVisit.ends_at == row.ends_at,
            DikidiVisit.amount_minor == row.amount_minor,
            DikidiVisit.channel == "browser",
            DikidiVisit.status.not_in(("removed", "cancelled")),
        )
    )
    candidates = [
        item
        for item in rows
        if (item.evidence or {}).get("services_complete") is True
        and _same_lines(row, item)
    ]
    if len(candidates) == 1:
        return Decision("matched", "corroborated_existing")
    if len(candidates) > 1:
        return Decision("held", "visit_match_ambiguous")
    return Decision("held", "visit_id_missing")


def decide_excel(
    session: Session,
    source: ExternalSource | None,
    row: VisitObservation,
    employee_id: UUID | None,
    *,
    captured_at,
) -> Decision:
    if source is None or employee_id is None:
        this_reason = (
            "employee_mapping_required"
            if row.external_id is None
            else "visit_employee_unmapped"
        )
        return Decision("held", this_reason)
    if row.external_id is None:
        return _known_candidate(session, source, row, employee_id)
    stored = session.get(DikidiVisit, (source.id, row.external_id))
    if stored is None:
        return Decision("create", "verified_external_id")
    if _same_observed_fields(row, employee_id, stored):
        return Decision("matched", "same_external_id")
    if stored.channel == "browser" or stored.employee_id != employee_id:
        return Decision("conflict", "visit_channel_conflict")
    if stored.observed_at > captured_at:
        return Decision("conflict", "earlier_observation")
    return Decision("update", "verified_external_id")


def _safe_row(row: VisitObservation, index: int, start: date) -> str:
    if row.reference and _CELL_REFERENCE.fullmatch(row.reference):
        offset = (row.starts_at.astimezone(MOSCOW).date() - start).days + 1
        return f"d{offset}:{row.reference}"
    return f"candidate-{index + 1}"


def build_preview(
    session: Session, source: ExternalSource | None, observation: Observation
) -> ImportPreview:
    decisions = Counter()
    reasons = Counter()
    items: list[PreviewItem] = []
    members = employee_ids(session, source) if source is not None else {}
    for index, row in enumerate(observation.visits.rows):
        decision = decide_excel(
            session,
            source,
            row,
            members.get(row.employee_external_id),
            captured_at=observation.captured_at,
        )
        decisions[decision.action] += 1
        reasons[decision.reason] += 1
        if len(items) < 100:
            items.append(
                PreviewItem(
                    _safe_row(row, index, observation.start_date),
                    decision.action,
                    decision.reason,
                )
            )
    requested = (observation.end_date - observation.start_date).days + 1
    covered = len(observation.file_days) if observation.file_days is not None else None
    return ImportPreview(
        candidates=len(observation.visits.rows),
        matched=decisions["matched"],
        held=decisions["held"],
        conflicts=decisions["conflict"],
        would_create=decisions["create"],
        would_update=decisions["update"],
        reasons=dict(reasons),
        items=tuple(items),
        covered_days=covered,
        missing_days=requested - covered if covered is not None else None,
    )
