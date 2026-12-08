"""Synchronize normalized snapshots and write an append-only attempt record."""

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from barberopt.integrations.contracts import (
    InvalidSnapshot,
    SnapshotSource,
    SourceBranch,
    SourceEmployee,
    SourceReadError,
    SourceService,
    SourceShift,
    SourceSnapshot,
    normalize_snapshot,
)
from barberopt.integrations.models import (
    ExternalIdentity,
    ExternalSource,
    ImportRun,
    ServiceReference,
)
from barberopt.organizations.models import Branch
from barberopt.scheduling.models import WorkShift
from barberopt.staff.models import Employee, EmployeeBranch

type Record = SourceBranch | SourceEmployee | SourceService | SourceShift
type Entity = Branch | Employee | ServiceReference | WorkShift
type EntityKind = Literal["branch", "employee", "service", "shift"]
type Action = Literal["created", "linked", "updated", "unchanged"]
type Bindings = Mapping[tuple[EntityKind, str], UUID]


class UnresolvedMapping(ValueError):
    """The referenced local entity is missing or belongs to a different organization."""


@dataclass(frozen=True, slots=True)
class RecordResult:
    kind: EntityKind
    external_id: str
    internal_id: UUID
    action: Action
    previous_digest: str | None
    current_digest: str

    def audit_entry(self) -> dict[str, str | None]:
        return {
            "kind": self.kind,
            "external_id": self.external_id,
            "internal_id": str(self.internal_id),
            "action": self.action,
            "previous_digest": self.previous_digest,
            "current_digest": self.current_digest,
        }


def _fingerprint(record: Record) -> str:
    fields = asdict(record)
    if isinstance(record, SourceShift):
        fields["starts_at"] = record.starts_at.isoformat()
        fields["ends_at"] = record.ends_at.isoformat()
    value = json.dumps(
        fields, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return sha256(value.encode("utf-8")).hexdigest()


def _store_record(
    session: Session,
    source: ExternalSource,
    known: Mapping[tuple[str, str], ExternalIdentity],
    bindings: Bindings,
    kind: EntityKind,
    record: Record,
    model: type[Entity],
    values: Mapping[str, str | UUID | datetime],
) -> RecordResult:
    key = kind, record.external_id
    mapping = known.get(key)
    bound_id = bindings.get(key)
    digest = _fingerprint(record)
    previous = mapping.payload_digest if mapping else None
    if mapping and bound_id is not None and bound_id != mapping.internal_id:
        raise UnresolvedMapping("explicit binding disagrees with the stored mapping")

    internal_id = mapping.internal_id if mapping else bound_id
    if internal_id is None:
        entity = model(organization_id=source.organization_id, **values)
        session.add(entity)
        session.flush()
        action: Action = "created"
    else:
        entity = session.get(model, internal_id)
        if entity is None or entity.organization_id != source.organization_id:
            raise UnresolvedMapping("mapping references an inaccessible entity")
        changed_fields = {
            name: value
            for name, value in values.items()
            if getattr(entity, name) != value
        }
        for name, value in changed_fields.items():
            setattr(entity, name, value)
        if mapping is None:
            action = "linked"
        elif previous != digest or changed_fields:
            action = "updated"
        else:
            action = "unchanged"

    if mapping is None:
        session.add(
            ExternalIdentity(
                source_id=source.id,
                kind=kind,
                external_id=record.external_id,
                internal_id=entity.id,
                payload_digest=digest,
            )
        )
    else:
        mapping.payload_digest = digest

    return RecordResult(kind, record.external_id, entity.id, action, previous, digest)


def _store_snapshot(
    session: Session,
    source: ExternalSource,
    snapshot: SourceSnapshot,
    bindings: Bindings,
) -> list[RecordResult]:
    known = {
        (mapping.kind, mapping.external_id): mapping
        for mapping in session.scalars(
            select(ExternalIdentity).where(ExternalIdentity.source_id == source.id)
        )
    }
    branches = {
        branch.external_id: _store_record(
            session,
            source,
            known,
            bindings,
            "branch",
            branch,
            Branch,
            {"code": branch.code, "name": branch.name},
        )
        for branch in snapshot.branches
    }
    employees = {
        employee.external_id: _store_record(
            session,
            source,
            known,
            bindings,
            "employee",
            employee,
            Employee,
            {"name": employee.name},
        )
        for employee in snapshot.employees
    }
    session.flush()
    memberships = [
        {
            "organization_id": source.organization_id,
            "employee_id": employees[employee.external_id].internal_id,
            "branch_id": branches[branch_id].internal_id,
        }
        for employee in snapshot.employees
        for branch_id in employee.branch_external_ids
    ]
    if memberships:
        session.execute(
            insert(EmployeeBranch).values(memberships).on_conflict_do_nothing()
        )

    services = [
        _store_record(
            session,
            source,
            known,
            bindings,
            "service",
            service,
            ServiceReference,
            {"name": service.name, "category": service.category},
        )
        for service in snapshot.services
    ]
    shifts = [
        _store_record(
            session,
            source,
            known,
            bindings,
            "shift",
            shift,
            WorkShift,
            {
                "branch_id": branches[shift.branch_external_id].internal_id,
                "employee_id": employees[shift.employee_external_id].internal_id,
                "starts_at": shift.starts_at,
                "ends_at": shift.ends_at,
            },
        )
        for shift in snapshot.shifts
    ]
    return [*branches.values(), *employees.values(), *services, *shifts]


def _lock_source(session: Session, organization_id: UUID, key: str) -> ExternalSource:
    session.execute(
        insert(ExternalSource)
        .values(organization_id=organization_id, key=key)
        .on_conflict_do_nothing(constraint="uq_external_source_org_key")
    )
    return session.scalars(
        select(ExternalSource)
        .where(
            ExternalSource.organization_id == organization_id, ExternalSource.key == key
        )
        .with_for_update()
    ).one()


def synchronize(
    session: Session,
    *,
    organization_id: UUID,
    source_key: str,
    adapter: SnapshotSource,
    bindings: Bindings | None = None,
) -> tuple[ImportRun, ExternalSource]:
    """Record an attempt within the caller's transaction.

    The PostgreSQL source lock orders both retrieval and writes for the same source.
    Omitted records and empty snapshots preserve the previous local data.
    """
    source = _lock_source(session, organization_id, source_key)
    started_at = datetime.now(UTC)
    results: list[RecordResult] = []
    error_code = None

    try:
        snapshot = normalize_snapshot(adapter.fetch_snapshot())
        if not snapshot.is_empty:
            with session.begin_nested():
                results = _store_snapshot(session, source, snapshot, bindings or {})
                session.flush()
    except SourceReadError:
        error_code = "source_unavailable"
    except InvalidSnapshot:
        error_code = "invalid_snapshot"
    except UnresolvedMapping:
        error_code = "unresolved_mapping"
    except IntegrityError:
        error_code = "conflicting_data"

    finished_at = max(started_at, datetime.now(UTC))
    if error_code is None:
        status = "empty" if snapshot.is_empty else "success"
        source.last_success_at = finished_at
    else:
        status = "error"
        results = []

    counts = Counter(result.action for result in results)
    run = ImportRun(
        source_id=source.id,
        status=status,
        error_code=error_code,
        started_at=started_at,
        finished_at=finished_at,
        created=counts["created"],
        linked=counts["linked"],
        updated=counts["updated"],
        unchanged=counts["unchanged"],
        changes=[
            result.audit_entry() for result in results if result.action != "unchanged"
        ],
    )
    session.add(run)
    session.flush()
    return run, source
