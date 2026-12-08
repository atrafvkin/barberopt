"""Apply browser and workbook observations to the same scoped source."""

import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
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
from barberopt.integrations.dikidi_data.evidence import (
    FIELD_NAMES,
    SECTIONS,
    FieldStatus,
    coverage_payload,
    dates,
    material_evidence,
    summarize,
    visit_changes,
)
from barberopt.integrations.dikidi_data.models import (
    DikidiExcelEmployeeAlias,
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
    text,
)
from barberopt.integrations.dikidi_data.reconcile import (
    ImportPreview,
    build_preview,
    decide_excel,
    employee_ids,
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
    excel_header: str | None = None,
) -> None:
    """Bind a confirmed external employee ID and optionally a reviewed file header."""
    if identifier(employee_external_id) is None:
        raise InvalidObservation("invalid_identifier")
    employee = session.get(Employee, employee_id)
    if employee is None or employee.organization_id != organization_id:
        raise InvalidObservation("invalid_employee")
    header = text(text(excel_header).casefold()) if excel_header is not None else None
    source, _ = _lock_scope(session, organization_id, branch_id, project_id)
    if header is not None:
        other = session.scalar(
            select(DikidiExcelEmployeeAlias.employee_external_id).where(
                DikidiExcelEmployeeAlias.source_id == source.id,
                DikidiExcelEmployeeAlias.header == header,
            )
        )
        if other is not None and other != employee_external_id:
            raise InvalidObservation("excel_employee_alias_conflict")
    existing = _identity(session, source.id, "employee", employee_external_id)
    if existing is not None and existing.internal_id != employee.id:
        raise InvalidObservation("employee_mapping_conflict")
    if existing is None:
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
    if header is not None:
        alias = session.get(DikidiExcelEmployeeAlias, (source.id, employee_external_id))
        if alias is None:
            session.add(
                DikidiExcelEmployeeAlias(
                    source_id=source.id,
                    employee_external_id=employee_external_id,
                    header=header,
                )
            )
        else:
            alias.header = header


def excel_employee_bindings(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    project_id: str,
) -> dict[str, str]:
    source = scoped_source(session, organization_id, branch_id, project_id)
    if source is None:
        return {}
    return dict(
        session.execute(
            select(
                DikidiExcelEmployeeAlias.header,
                DikidiExcelEmployeeAlias.employee_external_id,
            ).where(DikidiExcelEmployeeAlias.source_id == source.id)
        )
        .tuples()
        .all()
    )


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
            DikidiVisit.status != "removed",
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
        "evidence": visit.evidence,
    }


def _comparable(record: DikidiVisit | dict, name: str):
    value = record[name] if isinstance(record, dict) else getattr(record, name)
    if name == "services":
        return [
            {key: value for key, value in line.items() if value is not None}
            for line in value
        ]
    return value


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
        self.members = employee_ids(session, source)
        self.blocked_days: dict[str, set[date]] = defaultdict(set)
        self.scope_checks = {
            name: {
                proof.day: proof.scope_confirmed
                for proof in getattr(observation, name).evidence
            }
            for name in SECTIONS
        }

    def scope_allowed(self, section: str, day: date) -> bool:
        checks = self.scope_checks[section]
        return not checks or checks.get(day, False)

    def metadata_allowed(self, section: str) -> bool:
        checks = self.scope_checks[section]
        if not checks or any(checks.values()):
            return True
        self.hold(section, self.observation.end_date, "scope_unverified", {}, section)
        return False

    def hold(
        self, section: str, day: date, reason: str, details: dict, reference: str
    ) -> None:
        self.quality[section] = "partial"
        self.blocked_days[section].add(day)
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
        employee_rows = obs.employees.rows if self.metadata_allowed("employees") else ()
        service_rows = obs.services.rows if self.metadata_allowed("services") else ()
        for index, row in enumerate(employee_rows):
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
        for index, row in enumerate(service_rows):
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
            if not self.scope_allowed("schedule", row.day):
                self.hold("schedule", row.day, "scope_unverified", {}, str(index))
                continue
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

    def _record_missing_visits(self) -> None:
        """Check confirmed daily lists against visits still assigned to each day."""
        obs = self.observation
        if obs.channel != "browser":
            return
        listed: dict[date, Counter[str | None]] = defaultdict(Counter)
        for row in obs.visits.rows:
            day = row.starts_at.astimezone(MOSCOW).date()
            listed[day][row.external_id] += 1
        complete = {
            proof.day: proof.cancellations_covered is True
            for proof in obs.visits.evidence
            if proof.scope_confirmed
            and proof.list_complete is True
            and proof.listed_count == listed[proof.day].total()
        }
        if not complete:
            return

        retained = self.session.execute(
            select(DikidiVisit.day, DikidiVisit.status, DikidiVisit.external_id).where(
                DikidiVisit.source_id == self.source.id,
                DikidiVisit.day.in_(complete),
                DikidiVisit.observed_at <= obs.captured_at,
                DikidiVisit.status != "removed",
            )
        )
        missing = Counter(
            day
            for day, status, external_id in retained
            if external_id not in listed[day]
            and (status != "cancelled" or complete[day])
        )
        for day, count in missing.items():
            self.hold(
                "visits", day, "visit_missing_from_list", {"count": count}, "list_gap"
            )

    def visit(self, row: VisitObservation, index: int) -> None:
        day = row.starts_at.astimezone(MOSCOW).date()
        obs = self.observation
        if not self.scope_allowed("visits", day):
            self.hold("visits", day, "scope_unverified", {}, str(index))
            return
        details = {
            "starts_at": _json_date(row.starts_at),
            "ends_at": _json_date(row.ends_at),
            "reference": row.reference,
            "services": [asdict(line) for line in row.services],
            "amount_minor": row.amount_minor,
        }
        employee_id = self.members.get(row.employee_external_id)
        if obs.channel == "excel":
            decision = decide_excel(
                self.session, self.source, row, employee_id, captured_at=obs.captured_at
            )
            if decision.action == "matched":
                self.counts["matched"] += 1
                self.counts["visits"] += 1
                self.counts["unchanged"] += 1
                return
            if decision.action in {"held", "conflict"}:
                self.hold(
                    "visits", day, decision.reason, details, row.reference or str(index)
                )
                if decision.action == "conflict":
                    self.counts["conflicts"] += 1
                return
        stored = (
            self.session.get(DikidiVisit, (self.source.id, row.external_id))
            if row.external_id is not None
            else None
        )
        if (
            row.status == "removed"
            and row.status_observed is True
            and stored is not None
        ):
            if day != stored.day or (
                row.employee_external_id is not None
                and employee_id != stored.employee_id
            ):
                self.hold(
                    "visits",
                    day,
                    "visit_removal_identity_conflict",
                    details,
                    row.external_id,
                )
                return
            employee_id = stored.employee_id
            row = replace(row, starts_at=stored.starts_at, ends_at=stored.ends_at)
            day = stored.day
        if (
            row.external_id is None
            or employee_id is None
            or (row.status == "removed" and stored is None)
        ):
            reason = (
                "visit_id_missing"
                if row.external_id is None
                else "visit_employee_unmapped"
                if employee_id is None
                else "removed_visit_unmatched"
            )
            self.hold("visits", day, reason, details, row.reference or str(index))
            return
        if stored is not None and stored.observed_at > obs.captured_at:
            return
        if row.status == "unknown":
            self.quality["visits"] = "partial"
        if row.services and row.services_complete is False:
            self.quality["visits"] = "partial"

        values, evidence, status_conflict = visit_changes(
            row,
            stored,
            channel=obs.channel,
            observed_at=obs.captured_at,
            legacy_complete=obs.visits.state == "complete",
        )
        if status_conflict:
            self.hold(
                "visits", day, "visit_status_unverified", details, row.external_id
            )

        values.update(
            employee_id=employee_id,
            day=day,
            starts_at=row.starts_at,
            ends_at=row.ends_at
            or (
                stored.ends_at
                if stored is not None and stored.starts_at == row.starts_at
                else None
            ),
            channel=obs.channel,
        )
        _ensure_membership(
            self.session, self.branch.organization_id, self.branch.id, employee_id
        )
        created = stored is None
        same_old = stored is not None and all(
            _comparable(stored, name) == _comparable(values, name) for name in values
        )
        changed = not same_old or material_evidence(
            stored.evidence
        ) != material_evidence(evidence)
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
        for name, value in values.items():
            setattr(stored, name, value)
        stored.evidence = evidence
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
            obs.branch.name
            if obs.branch
            and (
                not any(self.scope_checks.values())
                or any(any(checks.values()) for checks in self.scope_checks.values())
            )
            else self.branch.name,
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
        if self.quality["visits"] == "empty" and not obs.visits.evidence:
            for day in _stored_visit_days(
                self.session, self.source, obs.start_date, obs.end_date
            ):
                self.hold("visits", day, "empty_visits_conflict", {}, "empty_slice")
        for index, row in enumerate(obs.visits.rows):
            self.visit(row, index)
        self.session.flush()
        self._record_missing_visits()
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
            "matched",
            "conflicts",
        ),
        0,
    )
    evidence = None
    qualities: dict[str, Quality] = dict.fromkeys(SECTIONS, "absent")
    if error_code is not None:
        status = "error"
        results = []
    else:
        qualities = handler.quality
        evidence = coverage_payload(normalized, handler.blocked_days)
        for name in SECTIONS:
            if not getattr(normalized, name).evidence:
                continue
            required = "local" if name == "visits" else "details"
            if any(
                day["fields"][required] == "partial"
                for day in evidence.get(name, {}).values()
            ):
                qualities[name] = "partial"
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
            evidence=evidence,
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


def preview_observation(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    observation: Observation,
) -> ImportPreview:
    normalized = normalize(observation)
    if normalized.channel != "excel":
        raise InvalidObservation("invalid_source")
    with session.no_autoflush:
        branch = session.get(Branch, branch_id)
        if branch is None or branch.organization_id != organization_id:
            raise InvalidObservation("invalid_scope")
        source = session.scalar(
            select(ExternalSource).where(
                ExternalSource.organization_id == organization_id,
                ExternalSource.key == _source_key(normalized.project_id),
            )
        )
        if source is not None and source.branch_id not in {None, branch_id}:
            raise InvalidObservation("scope_conflict")
        return build_preview(session, source, normalized)


def pending_review_count(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    project_id: str,
    start_date: date,
    end_date: date,
) -> int:
    period(start_date, end_date)
    source = scoped_source(session, organization_id, branch_id, project_id)
    if source is None:
        return 0
    return (
        session.scalar(
            select(func.count())
            .select_from(DikidiReview)
            .where(
                DikidiReview.source_id == source.id,
                DikidiReview.day.between(start_date, end_date),
            )
        )
        or 0
    )


@dataclass(frozen=True, slots=True)
class SectionStatus(FieldStatus):
    fields: dict[str, FieldStatus] = field(default_factory=dict)


def data_status(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    project_id: str,
    start_date: date,
    end_date: date,
) -> dict[str, SectionStatus]:
    """Describe each category and each proof dimension for the requested period."""
    period(start_date, end_date)
    requested = dates(start_date, end_date)
    source = scoped_source(session, organization_id, branch_id, project_id)
    latest: dict[tuple[str, str], dict[date, tuple[Quality, datetime]]] = defaultdict(
        dict
    )
    covered: dict[tuple[str, str], dict[date, datetime]] = defaultdict(dict)

    def remember(
        name: str, dimension: str, day: date, value: Quality, time: datetime
    ) -> None:
        if value == "absent":
            return
        key = name, dimension
        latest[key].setdefault(day, (value, time))
        if value in {"complete", "empty"}:
            covered[key].setdefault(day, time)

    if source is not None:
        known_visits = None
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
            affected = [
                day for day in requested if run.start_date <= day <= run.end_date
            ]
            evidence = run.evidence or {}
            for name in SECTIONS:
                state = run.sections[name]
                if state == "absent":
                    continue
                if name == "visits" and state == "empty" and known_visits is None:
                    known_visits = _stored_visit_days(
                        session, source, start_date, end_date
                    )
                by_day = evidence.get(name)
                for day in affected:
                    if (
                        run.channel == "excel"
                        and by_day
                        and day.isoformat() not in by_day
                    ):
                        continue
                    day_state = state
                    if name == "visits" and state == "empty":
                        # Historic runs sometimes marked an empty list despite durable visits.
                        earlier = known_visits.get(day) if known_visits else None
                        if earlier is not None and earlier <= run.captured_at:
                            day_state = "partial"
                    remember(name, "", day, day_state, run.captured_at)
                    dimensions = (
                        (by_day or {}).get(day.isoformat(), {}).get("fields", {})
                    )
                    for dimension in FIELD_NAMES[name]:
                        observed = dimensions.get(dimension, "partial")
                        if (
                            day_state == "partial"
                            and state == "empty"
                            and dimension != "list"
                        ):
                            observed = "partial"
                        remember(name, dimension, day, observed, run.captured_at)

    results = {}
    for name in SECTIONS:
        main = summarize(requested, latest[name, ""], covered[name, ""])
        fields = {
            dimension: summarize(
                requested, latest[name, dimension], covered[name, dimension]
            )
            for dimension in FIELD_NAMES[name]
        }
        results[name] = SectionStatus(**asdict(main), fields=fields)
    return results
