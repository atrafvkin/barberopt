from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from secrets import token_urlsafe
from uuid import UUID

import pytest
from sqlalchemy import func, select

from barberopt.bootstrap import bootstrap_demo
from barberopt.integrations.dikidi_data.contracts import (
    MOSCOW,
    EmployeeObservation,
    Interval,
    Observation,
    ScheduleDay,
    Section,
    ServiceLine,
    ServiceObservation,
    VisitObservation,
)
from barberopt.integrations.dikidi_data.metrics import daily_metrics
from barberopt.integrations.dikidi_data.models import (
    DikidiProfile,
    DikidiReview,
    DikidiRevision,
    DikidiRun,
    DikidiVisit,
)
from barberopt.integrations.dikidi_data.normalize import InvalidObservation
from barberopt.integrations.dikidi_data.sync import (
    apply_observation,
    bind_employee,
    data_status,
    set_service_category,
)
from barberopt.models import (
    Account,
    Branch,
    EmployeeBranch,
    ExternalSource,
    ImportRun,
    WorkShift,
)

DAY = date(2030, 1, 1)


@dataclass(frozen=True)
class Scope:
    org: UUID
    branch1: UUID
    branch2: UUID
    employee: UUID


@pytest.fixture
def scope(session_factory):
    with session_factory.begin() as db:
        org = bootstrap_demo(db, token_urlsafe(27))
        branches = db.scalars(
            select(Branch).where(Branch.organization_id == org.id).order_by(Branch.code)
        ).all()
        employee = db.scalar(
            select(Account.employee_id).where(
                Account.organization_id == org.id, Account.role == "master"
            )
        )
        return Scope(org.id, branches[0].id, branches[1].id, employee)


def hour(value):
    return datetime.combine(DAY, datetime.min.time(), tzinfo=MOSCOW) + timedelta(
        hours=value
    )


def observed(*, project="project-1", employee="worker-a"):
    return Observation(
        project,
        DAY,
        DAY,
        employees=Section(
            "complete",
            (EmployeeObservation(employee, "Демо Мастер", "Барбер", "Смена", True),),
        ),
        schedule=Section(
            "complete",
            (
                ScheduleDay(
                    employee,
                    DAY,
                    (Interval(hour(9), hour(12)), Interval(hour(13), hour(18))),
                ),
            ),
        ),
        services=Section(
            "complete",
            (
                ServiceObservation("service-1", "Стрижка Барбер", price_minor=100_000),
                ServiceObservation("service-2", "Камуфляж головы"),
            ),
        ),
        visits=Section(
            "complete",
            (
                VisitObservation(
                    "visit-1",
                    employee,
                    hour(10),
                    hour(11),
                    status="completed",
                    status_observed=True,
                    services_fulfilled=True,
                    services_complete=True,
                    services=(
                        ServiceLine("Стрижка Барбер", "service-1", quantity=1),
                        ServiceLine("Камуфляж головы", "service-2", quantity=1),
                    ),
                    amount_minor=140_000,
                ),
            ),
        ),
    )


def apply(db, scope, observation, *, branch=None):
    return apply_observation(
        db,
        organization_id=scope.org,
        branch_id=branch or scope.branch1,
        observation=observation,
    )


def bind(db, scope, *, project="project-1", employee="worker-a", branch=None):
    bind_employee(
        db,
        organization_id=scope.org,
        branch_id=branch or scope.branch1,
        project_id=project,
        employee_external_id=employee,
        employee_id=scope.employee,
    )


def count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def test_scoped_ids_deduplicate_and_preserve_explicit_cross_branch_link(
    session_factory, scope
):
    base = observed()
    with session_factory.begin() as db:
        bind(db, scope)
        bind(db, scope, project="project-2", employee="worker-b", branch=scope.branch2)
        first = apply(db, scope, base)
        second = apply(db, scope, base)
        other = apply(
            db,
            scope,
            observed(project="project-2", employee="worker-b"),
            branch=scope.branch2,
        )
        assert first.status == second.status == other.status == "success"
        assert second.counts["created"] == second.counts["updated"] == 0
        assert count(db, DikidiVisit) == 2
        assert count(db, DikidiProfile) == 6
        assert count(db, DikidiRevision) == 4
        assert count(db, WorkShift) == 4
        rows = list(db.scalars(select(DikidiVisit)))
        assert {visit.employee_id for visit in rows} == {scope.employee}
        assert {visit.branch_id for visit in rows} == {scope.branch1, scope.branch2}

        with pytest.raises(InvalidObservation, match="scope_conflict"):
            apply(db, scope, base, branch=scope.branch2)
        metrics = daily_metrics(
            db,
            organization_id=scope.org,
            branch_id=scope.branch1,
            project_id="project-1",
            employee_id=scope.employee,
            day=DAY,
        )
        assert (
            metrics.visits,
            metrics.completed_visits,
            metrics.completed_services,
        ) == (1, 1, 2)
        assert metrics.head_camouflages == 1
        assert metrics.quoted_cost_minor == 140_000

        set_service_category(
            db,
            organization_id=scope.org,
            branch_id=scope.branch1,
            project_id="project-1",
            external_id="service-2",
            category="beard_camouflage",
        )
        changed = daily_metrics(
            db,
            organization_id=scope.org,
            branch_id=scope.branch1,
            project_id="project-1",
            employee_id=scope.employee,
            day=DAY,
        )
        assert changed.beard_camouflages == 1 and changed.head_camouflages == 0


def test_confirmed_day_off_changes_only_source_shifts(session_factory, scope):
    with session_factory.begin() as db:
        bind(db, scope)
        base = observed()
        first = apply(db, scope, base)
        manual = WorkShift(
            organization_id=scope.org,
            branch_id=scope.branch1,
            employee_id=scope.employee,
            starts_at=hour(7),
            ends_at=hour(8),
        )
        db.add(manual)
        db.flush()
        partial = replace(
            base,
            captured_at=datetime.now(UTC),
            schedule=Section(
                "partial", (ScheduleDay("worker-a", DAY, complete=False),)
            ),
        )
        assert apply(db, scope, partial).section_quality["schedule"] == "partial"
        assert all(row.cancelled_at is None for row in db.scalars(select(WorkShift)))
        day_off = replace(
            base,
            captured_at=datetime.now(UTC),
            employees=Section(),
            visits=Section(),
            services=Section(),
            schedule=Section("complete", (ScheduleDay("worker-a", DAY, day_off=True),)),
        )
        assert apply(db, scope, day_off).status == "success"
        assert count(db, WorkShift) == 3
        assert manual.cancelled_at is None
        owned = list(db.scalars(select(WorkShift).where(WorkShift.id != manual.id)))
        assert all(row.cancelled_at is not None for row in owned)
        assert count(db, EmployeeBranch) == 2
        apply(db, scope, base)
        assert all(row.cancelled_at is not None for row in owned)
        apply(db, scope, replace(base, captured_at=datetime.now(UTC)))
        assert all(row.cancelled_at is None for row in owned)
        assert count(db, WorkShift) == 3
        assert count(db, DikidiRevision) == 4
        source = db.get(ExternalSource, first.source_id)
        assert source.branch_id == scope.branch1


def test_failure_does_not_mutate_data_and_empty_is_explicit(session_factory, scope):
    with session_factory.begin() as db:
        bind(db, scope)
        base = observed()
        applied = apply(db, scope, base)
        previous_ok = db.get(ExternalSource, applied.source_id).last_success_at
        invalid = replace(
            base,
            visits=Section(
                "complete", (replace(base.visits.rows[0], ends_at=hour(7)),)
            ),
        )
        failure = apply(db, scope, invalid)
        assert failure.status == "error"
        assert failure.error_code == "invalid_visit_interval"
        assert db.get(ExternalSource, applied.source_id).last_success_at == previous_ok
        assert count(db, DikidiVisit) == 1 and count(db, WorkShift) == 2
        empty_day = DAY + timedelta(days=1)
        clean_empty = Observation(
            "project-1", empty_day, empty_day, visits=Section("complete")
        )
        empty = apply(db, scope, clean_empty)
        assert empty.status == "empty" and count(db, DikidiVisit) == 1
        scope_keys = {
            "organization_id": scope.org,
            "branch_id": scope.branch1,
            "project_id": "project-1",
        }
        quality = data_status(
            db, **scope_keys, start_date=empty_day, end_date=empty_day
        )
        assert quality["visits"].state == "empty"
        assert quality["visits"].last_complete_at == clean_empty.captured_at

        retained = data_status(db, **scope_keys, start_date=DAY, end_date=DAY)
        assert retained["visits"].state == "complete"
        assert retained["schedule"].state == "complete"


def test_reconciliation_holds_idless_rows_and_versions_late_changes(
    session_factory, scope
):
    with session_factory.begin() as db:
        bind(db, scope)
        base = observed()
        browser = apply(db, scope, base)
        row = base.visits.rows[0]
        fallback = Observation(
            "project-1",
            DAY,
            DAY,
            channel="excel",
            visits=Section(
                "partial",
                (
                    replace(
                        row,
                        external_id=None,
                        employee_external_id=None,
                        reference="r2-c1",
                    ),
                    replace(row, services=(ServiceLine("Камуфляж бороды"),)),
                ),
            ),
        )
        result = apply(db, scope, fallback)
        apply(db, scope, fallback)
        assert result.status == "partial" and result.counts["held"] == 2
        assert count(db, DikidiReview) == 2 and count(db, DikidiVisit) == 1
        known = db.get(DikidiVisit, (browser.source_id, "visit-1"))
        assert known.status == "completed" and known.revision == 1

        cancelled = Observation(
            "project-1",
            DAY,
            DAY,
            visits=Section(
                "complete",
                (
                    replace(
                        row,
                        status="cancelled",
                        services=(),
                        services_complete=None,
                        services_fulfilled=None,
                    ),
                ),
            ),
        )
        apply(db, scope, cancelled)
        apply(db, scope, cancelled)
        assert count(db, DikidiVisit) == 1 and known.status == "cancelled"
        assert known.revision == 2 and len(known.services) == 2
        history = db.scalars(
            select(DikidiRevision)
            .where(DikidiRevision.kind == "visit")
            .order_by(DikidiRevision.happened_at)
        ).all()
        assert [version.snapshot["status"] for version in history] == [
            "completed",
            "cancelled",
        ]


def test_conflicting_empty_journal_keeps_visits_and_complete_coverage(
    session_factory, scope
):
    conflict_at = datetime.now(UTC)
    complete_at = conflict_at - timedelta(minutes=1)
    original = replace(observed(), captured_at=complete_at)
    empty = Observation(
        original.project_id,
        DAY,
        DAY,
        captured_at=conflict_at,
        visits=Section("complete"),
    )

    with session_factory.begin() as db:
        bind(db, scope)
        first = apply(db, scope, original)
        assert first.status == "success"
        source = db.get_one(ExternalSource, first.source_id)
        last_success = source.last_success_at
        for _ in range(2):
            held = apply(db, scope, empty)
            assert held.status == "partial"
            assert held.section_quality["visits"] == "partial"
            assert held.counts["held"] == 1
        assert source.last_success_at == last_success
        assert count(db, DikidiVisit) == 1
        visit = db.get_one(DikidiVisit, (first.source_id, "visit-1"))
        assert visit.status == "completed" and visit.revision == 1
        review = db.scalars(select(DikidiReview)).one()
        assert review.day == DAY and review.reason == "empty_visits_conflict"
        assert review.details == {}
        assert (
            db.scalar(
                select(func.count())
                .select_from(DikidiRevision)
                .where(DikidiRevision.kind == "visit")
            )
            == 1
        )

        # Simulate the former persisted format for a newer contradictory run.
        legacy = apply(
            db, scope, replace(empty, captured_at=conflict_at + timedelta(seconds=1))
        )
        saved = db.get_one(DikidiRun, legacy.run_id)
        saved.sections = {**saved.sections, "visits": "empty"}
        db.get_one(ImportRun, legacy.run_id).status = "empty"
        quality = data_status(
            db,
            organization_id=scope.org,
            branch_id=scope.branch1,
            project_id=original.project_id,
            start_date=DAY,
            end_date=DAY,
        )["visits"]
        assert quality.state == "partial"
        assert quality.observed_at == conflict_at + timedelta(seconds=1)
        assert quality.last_complete_at == complete_at
        assert quality.covered_days == 1
