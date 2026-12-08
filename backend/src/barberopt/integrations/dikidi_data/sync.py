"""Apply browser and workbook observations to the same scoped source."""

import json
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from barberopt.integrations.contracts import (
    InvalidSnapshot,
    SourceBranch,
    SourceEmployee,
    SourceService,
    SourceShift,
    SourceSnapshot,
    normalize_snapshot,
)
from barberopt.integrations.dikidi_data.catalog import (
    category_for,
    load_rules,
    store_rule,
)
from barberopt.integrations.dikidi_data.contracts import (
    MOSCOW,
    Observation,
    Quality,
    ScheduleDay,
    ServiceCategory,
    VisitObservation,
)
from barberopt.integrations.dikidi_data.models import (
    DikidiProfile,
    DikidiReview,
    DikidiRevision,
    DikidiRun,
    DikidiScheduleDay,
    DikidiVisit,
)
from barberopt.integrations.dikidi_data.normalize import (
    InvalidObservation,
    identifier,
    normalize,
    period,
)
from barberopt.integrations.models import ExternalIdentity, ExternalSource, ImportRun
from barberopt.integrations.sync import (
    RecordResult,
    UnresolvedMapping,
    lock_source,
    store_snapshot,
)
from barberopt.organizations.models import Branch
from barberopt.scheduling.models import WorkShift
from barberopt.staff.models import Employee, EmployeeBranch

SECTIONS = ("employees", "schedule", "services", "visits")


@dataclass(frozen=True, slots=True)
class ApplyResult:
    run_id: UUID
    status: str
    error_code: str | None
    section_quality: dict[str, Quality]
    counts: dict[str, int]
    source_id: UUID


def _source_key(project_id: str) -> str:
    if identifier(project_id) is None:
        raise InvalidObservation("invalid_source")
    return "dikidi:" + project_id


def scoped_source(
    session: Session, organization_id: UUID, branch_id: UUID, project_id: str
) -> ExternalSource | None:
    return session.scalar(
        select(ExternalSource).where(
            ExternalSource.organization_id == organization_id,
            ExternalSource.branch_id == branch_id,
            ExternalSource.key == _source_key(project_id),
        )
    )


def _lock_scope(
    session: Session, organization_id: UUID, branch_id: UUID, project_id: str
) -> tuple[ExternalSource, Branch]:
    branch = session.get(Branch, branch_id)
    if branch is None or branch.organization_id != organization_id:
        raise InvalidObservation("invalid_scope")
    source = lock_source(session, organization_id, _source_key(project_id))
    if source.branch_id is not None and source.branch_id != branch.id:
        raise InvalidObservation("scope_conflict")
    source.branch_id = branch.id
    return source, branch


def _identity(
    session: Session, source_id: UUID, kind: str, external_id: str | None
) -> ExternalIdentity | None:
    return (
        session.get(ExternalIdentity, (source_id, kind, external_id))
        if external_id
        else None
    )


def bind_employee(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    project_id: str,
    employee_external_id: str,
    employee_id: UUID,
) -> None:
    """Bind a confirmed external employee ID before its first independent import."""
    if identifier(employee_external_id) is None:
        raise InvalidObservation("invalid_identifier")
    employee = session.get(Employee, employee_id)
    if employee is None or employee.organization_id != organization_id:
        raise InvalidObservation("invalid_employee")
    source, _ = _lock_scope(session, organization_id, branch_id, project_id)
    existing = _identity(session, source.id, "employee", employee_external_id)
    if existing is not None:
        if existing.internal_id != employee.id:
            raise InvalidObservation("employee_mapping_conflict")
        return
    duplicate = session.scalar(
        select(ExternalIdentity.internal_id).where(
            ExternalIdentity.source_id == source.id,
            ExternalIdentity.kind == "employee",
            ExternalIdentity.internal_id == employee.id,
        )
    )
    if duplicate is not None:
        raise InvalidObservation("employee_mapping_conflict")
    session.add(
        ExternalIdentity(
            source_id=source.id,
            kind="employee",
            external_id=employee_external_id,
            internal_id=employee.id,
            payload_digest="0" * 64,
        )
    )
    _ensure_membership(session, organization_id, branch_id, employee.id)


def set_service_category(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    project_id: str,
    category: ServiceCategory,
    external_id: str | None = None,
    name: str | None = None,
) -> None:
    source, _ = _lock_scope(session, organization_id, branch_id, project_id)
    store_rule(session, source.id, category, external_id=external_id, name=name)


def _ensure_membership(
    session: Session, organization_id: UUID, branch_id: UUID, employee_id: UUID
) -> None:
    session.execute(
        insert(EmployeeBranch)
        .values(
            organization_id=organization_id,
            branch_id=branch_id,
            employee_id=employee_id,
        )
        .on_conflict_do_nothing()
    )


def _quality(observation: Observation) -> dict[str, Quality]:
    return {
        name: (
            "empty"
            if (section := getattr(observation, name)).state == "complete"
            and not section.rows
            else section.state
        )
        for name in SECTIONS
    }


def _stored_visit_days(
    session: Session, source: ExternalSource, start: date, end: date
) -> dict[date, datetime]:
    observations = session.execute(
        select(DikidiVisit.day, func.min(DikidiVisit.observed_at))
        .where(
            DikidiVisit.source_id == source.id,
            DikidiVisit.organization_id == source.organization_id,
            DikidiVisit.branch_id == source.branch_id,
            DikidiVisit.day.between(start, end),
        )
        .group_by(DikidiVisit.day)
        .order_by(DikidiVisit.day)
    )
    return dict(observations.all())


def _digest(value: dict) -> str:
    return sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _schedule_key(employee_id: str, day: date) -> str:
    return f"{len(employee_id)}:{employee_id}:{day.isoformat()}"


def _json_date(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _history_values(visit: DikidiVisit) -> dict:
    return {
        "employee_id": str(visit.employee_id),
        "day": visit.day.isoformat(),
        "starts_at": _json_date(visit.starts_at),
        "ends_at": _json_date(visit.ends_at),
        "status": visit.status,
        "services": visit.services,
        "amount_minor": visit.amount_minor,
        "discount_minor": visit.discount_minor,
        "channel": visit.channel,
        "revision": visit.revision,
    }


class _Import:
    def __init__(
        self,
        session: Session,
        source: ExternalSource,
        branch: Branch,
        observation: Observation,
    ) -> None:
        self.session = session
        self.source = source
        self.branch = branch
        self.observation = observation
        self.quality = _quality(observation)
        self.counts: Counter[str] = Counter()
        self.history: list[tuple[str, str, dict]] = []
        self.rules = load_rules(session, source.id)
        self.members = {
            mapping.external_id: mapping.internal_id
            for mapping in session.scalars(
                select(ExternalIdentity).where(
                    ExternalIdentity.source_id == source.id,
                    ExternalIdentity.kind == "employee",
                )
            )
        }

    def hold(
        self, section: str, day: date, reason: str, details: dict, reference: str
    ) -> None:
        self.quality[section] = "partial"
        self.counts["held"] += 1
        key = _digest(
            {
                "channel": self.observation.channel,
                "reason": reason,
                "day": day.isoformat(),
                "details": details,
                "reference": reference,
            }
        )
        proposal = insert(DikidiReview).values(
            source_id=self.source.id,
            fingerprint=key,
            day=day,
            reason=reason,
            details=details,
            last_seen_at=self.observation.captured_at,
        )
        self.session.execute(
            proposal.on_conflict_do_update(
                index_elements=["source_id", "fingerprint"],
                set_={"last_seen_at": proposal.excluded.last_seen_at},
                where=DikidiReview.last_seen_at < proposal.excluded.last_seen_at,
            )
        )

    def profile(self, kind: str, key: str, details: dict) -> bool:
        stored = self.session.get(DikidiProfile, (self.source.id, kind, key))
        timestamp = self.observation.captured_at
        if stored is not None and stored.observed_at > timestamp:
            return False
        known_details = {
            field: value
            for field, value in details.items()
            if value is not None and value != ()
        }
        if stored is None:
            self.session.add(
                DikidiProfile(
                    source_id=self.source.id,
                    kind=kind,
                    external_id=key,
                    details=known_details,
                    observed_at=timestamp,
                )
            )
        else:
            stored.details = {**stored.details, **known_details}
            stored.observed_at = timestamp
        return True

    def catalog(self) -> tuple[list[SourceEmployee], list[SourceService]]:
        employees: list[SourceEmployee] = []
        services: list[SourceService] = []
        obs = self.observation
        for index, row in enumerate(obs.employees.rows):
            if row.external_id is None:
                self.hold(
                    "employees", obs.end_date, "employee_id_missing", {}, str(index)
                )
                continue
            if not self.profile("employee", row.external_id, asdict(row)):
                continue
            internal = (
                self.session.get(Employee, self.members[row.external_id])
                if row.external_id in self.members
                else None
            )
            employees.append(
                SourceEmployee(
                    row.external_id,
                    internal.name if internal else row.name,
                    (obs.project_id,),
                )
            )
        for index, row in enumerate(obs.services.rows):
            if row.external_id is None:
                self.hold(
                    "services",
                    obs.end_date,
                    "service_id_missing",
                    {"name": row.name, "price_minor": row.price_minor},
                    str(index),
                )
                continue
            if not self.profile("service", row.external_id, asdict(row)):
                continue
            services.append(
                SourceService(
                    row.external_id,
                    row.name,
                    category_for(row.name, row.external_id, self.rules),
                )
            )
        return employees, services

    def collect_schedule(
        self, employees: dict[str, SourceEmployee]
    ) -> tuple[list[SourceShift], list[ScheduleDay]]:
        obs = self.observation
        shifts: list[SourceShift] = []
        accepted: list[ScheduleDay] = []
        for index, row in enumerate(obs.schedule.rows):
            key = row.employee_external_id
            if not key or (key not in employees and key not in self.members):
                self.hold(
                    "schedule", row.day, "schedule_employee_unmapped", {}, str(index)
                )
                continue
            if not row.complete or (not row.day_off and not row.intervals):
                self.hold(
                    "schedule", row.day, "schedule_day_incomplete", {}, str(index)
                )
                continue
            stored = self.session.get(DikidiScheduleDay, (self.source.id, key, row.day))
            if stored is not None and stored.observed_at > obs.captured_at:
                continue
            if key not in employees:
                person = self.session.get(Employee, self.members[key])
                if (
                    person is None
                    or person.organization_id != self.branch.organization_id
                ):
                    raise UnresolvedMapping("invalid scoped employee")
                employees[key] = SourceEmployee(key, person.name, (obs.project_id,))
            prefix = _schedule_key(key, row.day)
            shifts.extend(
                SourceShift(
                    f"{prefix}:{i}", obs.project_id, key, item.starts_at, item.ends_at
                )
                for i, item in enumerate(row.intervals)
            )
            accepted.append(row)
        return shifts, accepted

    def store_schedule(self, rows: list[ScheduleDay]) -> None:
        mappings = {
            mapping.external_id: mapping.internal_id
            for mapping in self.session.scalars(
                select(ExternalIdentity).where(
                    ExternalIdentity.source_id == self.source.id,
                    ExternalIdentity.kind == "shift",
                )
            )
        }
        shifts = {
            shift.id: shift
            for shift in self.session.scalars(
                select(WorkShift).where(
                    WorkShift.organization_id == self.branch.organization_id,
                    WorkShift.branch_id == self.branch.id,
                    WorkShift.id.in_(mappings.values()),
                )
            )
        }
        now = self.observation.captured_at
        for row in rows:
            key = row.employee_external_id
            prefix = _schedule_key(key, row.day)
            actual = {f"{prefix}:{i}" for i in range(len(row.intervals))}
            for external_id, shift_id in mappings.items():
                if not external_id.startswith(prefix + ":") or shift_id not in shifts:
                    continue
                shift = shifts[shift_id]
                if external_id in actual:
                    shift.cancelled_at = None
                elif shift.cancelled_at is None:
                    shift.cancelled_at = now
            intervals = [
                {
                    "starts_at": item.starts_at.isoformat(),
                    "ends_at": item.ends_at.isoformat(),
                }
                for item in row.intervals
            ]
            stored = self.session.get(DikidiScheduleDay, (self.source.id, key, row.day))
            if (
                stored is None
                or stored.intervals != intervals
                or stored.day_off != row.day_off
            ):
                self.history.append(
                    (
                        "schedule",
                        prefix,
                        {"day_off": row.day_off, "intervals": intervals},
                    )
                )
            if stored is None:
                stored = DikidiScheduleDay(
                    source_id=self.source.id, employee_external_id=key, day=row.day
                )
                self.session.add(stored)
            stored.day_off = row.day_off
            stored.intervals = intervals
            stored.observed_at = now
            self.counts["scheduled_days"] += 1

    def visit(self, row: VisitObservation, index: int) -> None:
        day = row.starts_at.astimezone(MOSCOW).date()
        obs = self.observation
        details = {
            "starts_at": _json_date(row.starts_at),
            "ends_at": _json_date(row.ends_at),
            "reference": row.reference,
            "services": [asdict(line) for line in row.services],
            "amount_minor": row.amount_minor,
        }
        employee_id = self.members.get(row.employee_external_id)
        if row.external_id is None or employee_id is None:
            reason = (
                "visit_id_missing"
                if row.external_id is None
                else "visit_employee_unmapped"
            )
            self.hold("visits", day, reason, details, row.reference or str(index))
            return
        stored = self.session.get(DikidiVisit, (self.source.id, row.external_id))
        if stored is not None and stored.observed_at > obs.captured_at:
            return
        lines = [asdict(line) for line in row.services]
        if row.status == "unknown" or (row.status == "completed" and not row.services):
            self.quality["visits"] = "partial"
        complete_lines = (
            row.services_complete
            if row.services_complete is not None
            else obs.visits.state == "complete"
        )
        if (
            stored is not None
            and stored.channel == "browser"
            and obs.channel == "excel"
        ):
            if (
                employee_id != stored.employee_id
                or row.starts_at != stored.starts_at
                or (row.ends_at is not None and row.ends_at != stored.ends_at)
                or (row.status != "unknown" and row.status != stored.status)
                or (lines and lines != stored.services)
                or (
                    row.amount_minor is not None
                    and row.amount_minor != stored.amount_minor
                )
                or (
                    row.discount_minor is not None
                    and row.discount_minor != stored.discount_minor
                )
            ):
                self.hold(
                    "visits", day, "visit_channel_conflict", details, row.external_id
                )
            else:
                self.counts["visits"] += 1
                self.counts["unchanged"] += 1
            return
        if (
            stored is not None
            and not complete_lines
            and stored.services
            and lines != stored.services
        ):
            lines = stored.services
            self.quality["visits"] = "partial"
        values = {
            "employee_id": employee_id,
            "day": day,
            "starts_at": row.starts_at,
            "ends_at": row.ends_at
            or (
                stored.ends_at
                if stored is not None and stored.starts_at == row.starts_at
                else None
            ),
            "status": stored.status
            if stored is not None and row.status == "unknown"
            else row.status,
            "services": lines
            if complete_lines and row.services_complete is True
            else (lines or (stored.services if stored else [])),
            "amount_minor": row.amount_minor
            if row.amount_minor is not None
            else (stored.amount_minor if stored else None),
            "discount_minor": row.discount_minor
            if row.discount_minor is not None
            else (stored.discount_minor if stored else None),
            "channel": obs.channel,
        }
        if values["ends_at"] is not None and values["starts_at"] >= values["ends_at"]:
            # An omitted end may not be carried over if the appointment moved past it.
            values["ends_at"] = None
        _ensure_membership(
            self.session, self.branch.organization_id, self.branch.id, employee_id
        )
        created = stored is None
        changed = created or any(
            getattr(stored, field) != value for field, value in values.items()
        )
        if created:
            stored = DikidiVisit(
                source_id=self.source.id,
                external_id=row.external_id,
                organization_id=self.branch.organization_id,
                branch_id=self.branch.id,
                revision=1,
            )
            self.session.add(stored)
        elif changed:
            stored.revision += 1
        for field, value in values.items():
            setattr(stored, field, value)
        stored.observed_at = obs.captured_at
        self.counts["visits"] += 1
        self.counts[
            "created" if created else "updated" if changed else "unchanged"
        ] += 1
        if changed:
            self.history.append(("visit", row.external_id, _history_values(stored)))

    def apply(self) -> list[RecordResult]:
        obs = self.observation
        employee_rows, services = self.catalog()
        employees = {row.external_id: row for row in employee_rows}
        shifts, accepted_days = self.collect_schedule(employees)
        branch = SourceBranch(
            obs.project_id,
            "linked-branch",
            obs.branch.name if obs.branch else self.branch.name,
        )
        snapshot = normalize_snapshot(
            SourceSnapshot(
                (branch,), tuple(employees.values()), tuple(services), tuple(shifts)
            )
        )
        snapshot = replace(
            snapshot, branches=(replace(snapshot.branches[0], code=self.branch.code),)
        )
        results = store_snapshot(
            self.session,
            self.source,
            snapshot,
            {("branch", obs.project_id): self.branch.id},
        )
        self.session.flush()
        self.members.update(
            {
                result.external_id: result.internal_id
                for result in results
                if result.kind == "employee"
            }
        )
        self.store_schedule(accepted_days)
        if self.quality["visits"] == "empty":
            for day in _stored_visit_days(
                self.session, self.source, obs.start_date, obs.end_date
            ):
                self.hold("visits", day, "empty_visits_conflict", {}, "empty_slice")
        for index, row in enumerate(obs.visits.rows):
            self.visit(row, index)
        self.session.flush()
        self.counts.update(result.action for result in results)
        return results


def apply_observation(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    observation: Observation,
) -> ApplyResult:
    """Store one validated observation in the caller's transaction.

    A source lock serializes both transports. A savepoint contains every data change,
    while the outer transaction retains a sanitized failure record if validation fails.
    """
    period(observation.start_date, observation.end_date)
    if observation.channel not in {"browser", "excel"}:
        raise InvalidObservation("invalid_source")
    source, branch = _lock_scope(
        session, organization_id, branch_id, observation.project_id
    )
    started = datetime.now(UTC)
    results: list[RecordResult] = []
    error_code = None
    handler = None
    captured = started
    try:
        normalized = normalize(observation)
        captured = normalized.captured_at
        with session.begin_nested():
            handler = _Import(session, source, branch, normalized)
            results = handler.apply()
    except InvalidObservation as error:
        error_code = error.code
    except (InvalidSnapshot, UnresolvedMapping, IntegrityError):
        error_code = "conflicting_observation"

    finished = max(started, datetime.now(UTC))
    counts = dict.fromkeys(
        (
            "created",
            "linked",
            "updated",
            "unchanged",
            "held",
            "scheduled_days",
            "visits",
        ),
        0,
    )
    qualities: dict[str, Quality] = dict.fromkeys(SECTIONS, "absent")
    if error_code is not None:
        status = "error"
        results = []
    else:
        qualities = handler.quality
        counts.update(handler.counts)
        seen = set(qualities.values()) - {"absent"}
        if not seen or "partial" in seen:
            status = "partial"
        elif seen == {"empty"}:
            status = "empty"
        else:
            status = "success"
        if status in {"success", "empty"}:
            source.last_success_at = finished

    run = ImportRun(
        source_id=source.id,
        status=status,
        error_code=error_code,
        started_at=started,
        finished_at=finished,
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
    session.add(
        DikidiRun(
            run_id=run.id,
            source_id=source.id,
            channel=observation.channel,
            start_date=observation.start_date,
            end_date=observation.end_date,
            captured_at=captured,
            sections=qualities,
            counts=counts,
        )
    )
    if error_code is None:
        session.add_all(
            DikidiRevision(
                source_id=source.id,
                run_id=run.id,
                kind=kind,
                external_key=key,
                happened_at=captured,
                snapshot=snapshot,
            )
            for kind, key, snapshot in handler.history
        )
    session.flush()
    return ApplyResult(run.id, status, error_code, qualities, counts, source.id)


@dataclass(frozen=True, slots=True)
class SectionStatus:
    state: Quality
    observed_at: datetime | None
    last_complete_at: datetime | None
    covered_days: int
    requested_days: int


def data_status(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    project_id: str,
    start_date: date,
    end_date: date,
) -> dict[str, SectionStatus]:
    """Describe the latest successful evidence and independent full-period coverage."""
    period(start_date, end_date)
    days = {
        date.fromordinal(index)
        for index in range(start_date.toordinal(), end_date.toordinal() + 1)
    }
    source = scoped_source(session, organization_id, branch_id, project_id)
    latest: dict[str, dict[date, tuple[Quality, datetime]]] = {
        name: {} for name in SECTIONS
    }
    covered: dict[str, dict[date, datetime]] = {name: {} for name in SECTIONS}
    if source is not None:
        visit_evidence: dict[date, datetime] | None = None
        runs = session.scalars(
            select(DikidiRun)
            .join(ImportRun, ImportRun.id == DikidiRun.run_id)
            .where(
                DikidiRun.source_id == source.id,
                DikidiRun.start_date <= end_date,
                DikidiRun.end_date >= start_date,
                ImportRun.status != "error",
            )
            .order_by(DikidiRun.captured_at.desc(), ImportRun.finished_at.desc())
        )
        for run in runs:
            affected = [day for day in days if run.start_date <= day <= run.end_date]
            for name in SECTIONS:
                state = run.sections[name]
                if state == "absent":
                    continue
                if name == "visits" and state == "empty" and visit_evidence is None:
                    visit_evidence = _stored_visit_days(
                        session, source, start_date, end_date
                    )
                for day in affected:
                    day_state = state
                    if name == "visits" and state == "empty":
                        # Older runs may have recorded empty coverage despite
                        # visit evidence already available at capture time.
                        observed_at = (
                            visit_evidence.get(day) if visit_evidence else None
                        )
                        if observed_at is not None and observed_at <= run.captured_at:
                            day_state = "partial"
                    latest[name].setdefault(day, (day_state, run.captured_at))
                    if day_state in {"complete", "empty"}:
                        covered[name].setdefault(day, run.captured_at)
            if all(len(covered[name]) == len(days) for name in SECTIONS):
                break

    statuses: dict[str, SectionStatus] = {}
    for name in SECTIONS:
        recent = latest[name]
        history = covered[name]
        states = {state for state, _ in recent.values()}
        if not states:
            quality = "absent"
        elif "partial" in states or set(recent) != days:
            quality = "partial"
        elif states == {"empty"}:
            quality = "empty"
        else:
            quality = "complete"
        statuses[name] = SectionStatus(
            state=quality,
            observed_at=max((stamp for _, stamp in recent.values()), default=None),
            last_complete_at=min(history.values()) if set(history) == days else None,
            covered_days=len(history),
            requested_days=len(days),
        )
    return statuses
