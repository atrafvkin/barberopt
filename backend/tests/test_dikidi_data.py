from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from secrets import token_urlsafe
from uuid import UUID

import pytest
from sqlalchemy import func, select

from barberopt.bootstrap import bootstrap_demo
from barberopt.integrations.dikidi_data.contracts import (
    MOSCOW,
    DayEvidence,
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
    excel_employee_bindings,
    pending_review_count,
    preview_observation,
    set_service_category,
)
from barberopt.models import (
    Account,
    Branch,
    Employee,
    EmployeeBranch,
    ExternalSource,
    ImportRun,
    Organization,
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


def scope_args(scope, *, branch=None, project="project-1"):
    return {
        "organization_id": scope.org,
        "branch_id": branch or scope.branch1,
        "project_id": project,
    }


def proof(
    count,
    *,
    scope_valid=True,
    details=True,
    statuses=True,
    cancellations=True,
):
    return DayEvidence(
        DAY,
        scope_valid,
        list_complete=True,
        details_complete=details,
        statuses_complete=statuses,
        cancellations_covered=cancellations,
        listed_count=count,
    )


def test_list_proof_does_not_confirm_status_or_fulfillment(session_factory, scope):
    with session_factory.begin() as db:
        bind(db, scope)
        base = observed()
        common = base.visits.rows[0]
        rows = (
            replace(
                common,
                external_id="arrival",
                status="arrived",
                services_fulfilled=None,
                amount_minor=140_000,
            ),
            replace(
                common,
                external_id="legacy",
                status="completed",
                status_observed=None,
                services_fulfilled=None,
            ),
            replace(
                common,
                external_id="enabled",
                status="confirmed",
                services_fulfilled=None,
            ),
            replace(
                common,
                external_id="planned",
                status="planned",
                services_fulfilled=None,
            ),
            replace(
                common,
                external_id="later",
                status="unknown",
                status_observed=False,
                services_fulfilled=None,
                services_complete=False,
                services=(),
                amount_minor=None,
            ),
            replace(
                common,
                external_id="actually-performed",
                status="arrived",
                services=(
                    ServiceLine(
                        "Камуфляж головы",
                        "service-2",
                        discount_minor=5_000,
                        quantity=2,
                        fulfilled=True,
                        price_basis="line",
                        amount_minor=45_000,
                    ),
                ),
            ),
            replace(
                common,
                external_id="unknown-service",
                status="planned",
                services=(ServiceLine("Услуга без классификации", "missing-id"),),
                services_fulfilled=None,
            ),
        )
        result = apply(
            db,
            scope,
            replace(
                base,
                visits=Section(
                    "partial",
                    rows,
                    (
                        proof(
                            len(rows),
                            details=False,
                            statuses=False,
                            cancellations=False,
                        ),
                    ),
                ),
            ),
        )
        assert result.status == "partial"
        fields = data_status(db, **scope_args(scope), start_date=DAY, end_date=DAY)[
            "visits"
        ].fields
        assert fields["list"].state == fields["local"].state == "complete"
        assert fields["details"].state == fields["statuses"].state == "partial"
        assert fields["cancellations"].last_complete_at is None

        metrics = daily_metrics(
            db, **scope_args(scope), employee_id=scope.employee, day=DAY
        )
        assert metrics.arrived == 3 and metrics.confirmed_bookings == 1
        assert metrics.planned == 2 and metrics.unknown_statuses == 1
        assert metrics.completed_services == metrics.head_camouflages == 2
        assert metrics.confirmed_cost_minor == 45_000
        assert metrics.unmapped_services == 1
        assert metrics.measures["completed_services"].known_minimum == 2
        assert metrics.measures["completed_services"].value is None
        assert metrics.measures["confirmed_cost_minor"].channels == ("browser",)
        assert metrics.measures["cancellations"].quality == "unknown"


def test_failed_scope_and_missing_rows_preserve_history_until_explicit_removal(
    session_factory, scope
):
    with session_factory.begin() as db:
        bind(db, scope)
        base = observed()
        original = apply(db, scope, base)
        row = base.visits.rows[0]
        wrong_scope = replace(
            base,
            captured_at=datetime.now(UTC),
            schedule=Section(
                "complete",
                (ScheduleDay("worker-a", DAY, day_off=True),),
                (proof(1, scope_valid=False),),
            ),
            visits=Section(
                "complete",
                (replace(row, status="cancelled"),),
                (proof(1, scope_valid=False),),
            ),
        )
        wrong = apply(db, scope, wrong_scope)
        assert wrong.status == "partial" and wrong.counts["held"] == 2
        record = db.get_one(DikidiVisit, (original.source_id, "visit-1"))
        assert record.status == "completed" and record.revision == 1
        assert all(item.cancelled_at is None for item in db.scalars(select(WorkShift)))

        fewer = Observation(
            "project-1",
            DAY,
            DAY,
            visits=Section(
                "complete",
                (replace(row, external_id="another"),),
                (proof(1),),
            ),
        )
        gap = apply(db, scope, fewer)
        assert gap.status == "partial" and gap.counts["held"] == 1
        assert (
            "visit_missing_from_list" in db.scalars(select(DikidiReview.reason)).all()
        )
        state = data_status(db, **scope_args(scope), start_date=DAY, end_date=DAY)[
            "visits"
        ]
        assert state.fields["list"].state == "complete"
        assert state.fields["local"].state == "partial"
        assert count(db, DikidiVisit) == 2 and record.status == "completed"

        removal = Observation(
            "project-1",
            DAY,
            DAY,
            visits=Section(
                "partial",
                (
                    VisitObservation(
                        "visit-1",
                        None,
                        hour(10),
                        status="removed",
                        status_observed=True,
                    ),
                ),
            ),
        )
        apply(db, scope, removal)
        assert count(db, DikidiVisit) == 2 and record.status == "removed"
        assert record.employee_id == scope.employee and record.revision == 2
        revisions = db.scalars(
            select(DikidiRevision)
            .where(
                DikidiRevision.kind == "visit", DikidiRevision.external_key == "visit-1"
            )
            .order_by(DikidiRevision.happened_at)
        ).all()
        assert [version.snapshot["status"] for version in revisions] == [
            "completed",
            "removed",
        ]


def test_visit_move_clears_old_day_only_after_reconciliation(session_factory, scope):
    with session_factory.begin() as db:
        bind(db, scope)
        base = observed()
        original = apply(
            db, scope, replace(base, visits=replace(base.visits, evidence=(proof(1),)))
        )
        row = base.visits.rows[0]
        one_day = timedelta(days=1)
        next_day = DAY + one_day
        moved = replace(
            row, starts_at=row.starts_at + one_day, ends_at=row.ends_at + one_day
        )
        confirmed_next_day = replace(proof(1), day=next_day)
        for candidate, day_proof in (
            (moved, replace(confirmed_next_day, scope_confirmed=False)),
            (replace(moved, employee_external_id="unmapped-id"), confirmed_next_day),
        ):
            apply(
                db,
                scope,
                Observation(
                    "project-1",
                    DAY,
                    next_day,
                    visits=Section("complete", (candidate,), (proof(0), day_proof)),
                ),
            )
            previous = data_status(
                db, **scope_args(scope), start_date=DAY, end_date=DAY
            )
            assert previous["visits"].fields["list"].state == "empty"
            assert previous["visits"].fields["local"].state == "partial"
            assert (
                db.get_one(DikidiVisit, (original.source_id, row.external_id)).day
                == DAY
            )

        assert (
            "visit_missing_from_list"
            in db.scalars(
                select(DikidiReview.reason).where(DikidiReview.day == DAY)
            ).all()
        )
        apply(
            db,
            scope,
            Observation(
                "project-1",
                DAY,
                next_day,
                visits=Section("complete", (moved,), (proof(0), confirmed_next_day)),
            ),
        )
        previous = data_status(db, **scope_args(scope), start_date=DAY, end_date=DAY)
        assert previous["visits"].fields["local"].state == "empty"
        assert count(db, DikidiVisit) == 1
        visit = db.get_one(DikidiVisit, (original.source_id, row.external_id))
        assert visit.day == next_day and visit.revision == 2


def test_sparse_refresh_preserves_proven_line_values_without_new_versions(
    session_factory, scope
):
    with session_factory.begin() as db:
        bind(db, scope)
        base = observed()
        row = replace(
            base.visits.rows[0],
            services=(
                ServiceLine(
                    "Камуфляж головы",
                    "service-2",
                    price_minor=40_000,
                    discount_minor=5_000,
                    quantity=2,
                    fulfilled=True,
                    price_basis="line",
                    amount_minor=35_000,
                ),
            ),
        )
        first = apply(
            db, scope, replace(base, visits=Section("complete", (row,), (proof(1),)))
        )
        record = db.get_one(DikidiVisit, (first.source_id, "visit-1"))
        old_amount = record.evidence["origins"]["amount_minor"]
        old_cost = record.evidence["origins"]["confirmed_cost"]
        sparse = Observation(
            "project-1",
            DAY,
            DAY,
            visits=Section(
                "complete",
                (
                    replace(
                        row,
                        status="unknown",
                        status_observed=False,
                        amount_minor=None,
                        services=(ServiceLine("Камуфляж головы", "service-2"),),
                        services_fulfilled=None,
                    ),
                ),
                (proof(1, statuses=False),),
            ),
        )
        apply(db, scope, sparse)
        assert record.amount_minor == 140_000 and record.status == "completed"
        assert record.revision == 1
        assert record.services[0]["amount_minor"] == 35_000
        assert record.services[0]["quantity"] == 2
        assert record.services[0]["discount_minor"] == 5_000
        assert record.evidence["origins"]["amount_minor"] == old_amount
        assert record.evidence["origins"]["confirmed_cost"] == old_cost


def test_preview_is_read_only_and_reconciles_exact_existing_appointment(
    session_factory, scope
):
    with session_factory.begin() as db:
        bind(db, scope)
        base = observed()
        seeded = apply(db, scope, base)
        data = base.visits.rows[0]
        constructed = replace(
            data,
            external_id=None,
            status="unknown",
            status_observed=None,
            services_complete=None,
            services_fulfilled=None,
            reference="r2-c1",
        )
        fallback = Observation(
            "project-1",
            DAY,
            DAY,
            channel="excel",
            visits=Section(
                "partial",
                (
                    constructed,
                    replace(constructed, employee_external_id=None, reference="r3-c1"),
                    replace(data, amount_minor=1, reference="r4-c1"),
                ),
            ),
        )
        before = count(db, DikidiVisit)
        pending = Branch(organization_id=scope.org, code="unsaved-fixture", name="Демо")
        db.add(pending)
        preview = preview_observation(
            db,
            organization_id=scope.org,
            branch_id=scope.branch1,
            observation=fallback,
        )
        assert pending.id is None
        db.expunge(pending)
        assert count(db, DikidiVisit) == before == 1 and count(db, DikidiReview) == 0
        assert (
            preview.candidates,
            preview.matched,
            preview.held,
            preview.conflicts,
        ) == (3, 1, 1, 1)
        assert preview.items[0].row == "d1:r2-c1"
        assert "worker-a" not in repr(preview)

        first = apply(db, scope, fallback)
        second = apply(db, scope, fallback)
        assert first.counts["matched"] == second.counts["matched"] == 1
        assert first.counts["conflicts"] == second.counts["conflicts"] == 1
        assert count(db, DikidiReview) == 2
        assert (
            pending_review_count(db, **scope_args(scope), start_date=DAY, end_date=DAY)
            == 2
        )
        assert (
            pending_review_count(
                db,
                **scope_args(scope, branch=scope.branch2),
                start_date=DAY,
                end_date=DAY,
            )
            == 0
        )
        recovered = apply(db, scope, replace(base, captured_at=datetime.now(UTC)))
        assert recovered.counts["created"] == 0
        assert count(db, DikidiVisit) == 1
        assert (
            db.get_one(DikidiVisit, (seeded.source_id, "visit-1")).amount_minor
            == 140_000
        )

        other = replace(
            base,
            captured_at=datetime.now(UTC),
            visits=Section(
                "complete", (replace(data, external_id="equally-plausible"),)
            ),
        )
        apply(db, scope, other)
        ambiguous = preview_observation(
            db,
            organization_id=scope.org,
            branch_id=scope.branch1,
            observation=fallback,
        )
        assert (
            ambiguous.matched == 0 and ambiguous.reasons["visit_match_ambiguous"] == 1
        )


def test_legacy_presence_is_not_a_complete_zero_and_confirmed_empty_is(
    session_factory, scope
):
    with session_factory.begin() as db:
        bind(db, scope)
        base = observed()
        legacy = replace(
            base.visits.rows[0],
            status="completed",
            status_observed=None,
            services_fulfilled=None,
            services_complete=None,
        )
        apply(db, scope, replace(base, visits=Section("complete", (legacy,))))
        metrics = daily_metrics(
            db, **scope_args(scope), employee_id=scope.employee, day=DAY
        )
        assert metrics.arrived == 1 and metrics.completed_services == 0
        assert metrics.measures["completed_services"].quality == "unknown"
        assert metrics.measures["completed_services"].known_minimum is None

        empty_day = DAY + timedelta(days=1)
        empty = Observation(
            "project-1",
            empty_day,
            empty_day,
            visits=Section(
                "complete",
                evidence=(replace(proof(0), day=empty_day),),
            ),
        )
        assert apply(db, scope, empty).status == "empty"
        metrics = daily_metrics(
            db, **scope_args(scope), employee_id=scope.employee, day=empty_day
        )
        assert metrics.measures["visits"].value == 0
        assert metrics.measures["completed_services"].quality == "complete"
        assert metrics.measures["quoted_cost_minor"].value == 0


def test_file_preview_counts_missing_dates_and_does_not_change_their_freshness(
    session_factory, scope
):
    with session_factory.begin() as db:
        bind(db, scope)
        next_day = DAY + timedelta(days=1)
        one_day = Observation(
            "project-1",
            next_day,
            next_day,
            visits=Section("complete", evidence=(replace(proof(0), day=next_day),)),
        )
        apply(db, scope, one_day)
        same_day = {"start_date": next_day, "end_date": next_day}
        before = data_status(db, **scope_args(scope), **same_day)["visits"]
        upload = Observation(
            "project-1",
            DAY,
            next_day,
            channel="excel",
            visits=Section("partial"),
            file_days=(DAY,),
        )
        plan = preview_observation(
            db, organization_id=scope.org, branch_id=scope.branch1, observation=upload
        )
        assert plan.covered_days == plan.missing_days == 1
        assert apply(db, scope, upload).status == "partial"
        assert data_status(db, **scope_args(scope), **same_day)["visits"] == before


def test_reviewed_excel_aliases_and_affiliations_are_scoped(session_factory, scope):
    with session_factory.begin() as db:
        bind(db, scope)
        bind_employee(
            db,
            **scope_args(scope),
            employee_external_id="worker-a",
            employee_id=scope.employee,
            excel_header="Тестовый  мастер",
        )
        bind_employee(
            db,
            **scope_args(scope, branch=scope.branch2, project="project-2"),
            employee_external_id="worker-b",
            employee_id=scope.employee,
            excel_header="Тестовый мастер",
        )
        other = Employee(organization_id=scope.org, name="Другой тестовый мастер")
        db.add(other)
        db.flush()
        with pytest.raises(InvalidObservation, match="excel_employee_alias_conflict"):
            bind_employee(
                db,
                **scope_args(scope),
                employee_external_id="another-id",
                employee_id=other.id,
                excel_header="тестовый мастер",
            )
        assert excel_employee_bindings(db, **scope_args(scope)) == {
            "тестовый мастер": "worker-a"
        }
        assert excel_employee_bindings(
            db, **scope_args(scope, branch=scope.branch2, project="project-2")
        ) == {"тестовый мастер": "worker-b"}
        assert not excel_employee_bindings(
            db, **scope_args(scope, branch=scope.branch2)
        )

        apply(db, scope, observed())
        apply(
            db,
            scope,
            Observation(
                "project-1",
                DAY,
                DAY,
                employees=Section("complete", evidence=(proof(0),)),
            ),
        )
        memberships = db.scalars(
            select(EmployeeBranch.branch_id).where(
                EmployeeBranch.organization_id == scope.org,
                EmployeeBranch.employee_id == scope.employee,
            )
        )
        assert set(memberships) == {scope.branch1, scope.branch2}
        account = db.scalar(
            select(Account).where(Account.employee_id == scope.employee)
        )
        assert account is not None and account.disabled_at is None

        foreign = Organization(slug="isolated-org-fixture", name="Другая организация")
        db.add(foreign)
        db.flush()
        foreign_scope = {**scope_args(scope), "organization_id": foreign.id}
        assert not excel_employee_bindings(db, **foreign_scope)
        with pytest.raises(InvalidObservation, match="invalid_scope"):
            apply_observation(
                db,
                organization_id=foreign.id,
                branch_id=scope.branch1,
                observation=observed(),
            )
        with pytest.raises(InvalidObservation, match="invalid_scope"):
            preview_observation(
                db,
                organization_id=foreign.id,
                branch_id=scope.branch1,
                observation=Observation("project-1", DAY, DAY, channel="excel"),
            )
        metrics = daily_metrics(
            db, **foreign_scope, employee_id=scope.employee, day=DAY
        )
        assert metrics.measures["visits"].value is None
