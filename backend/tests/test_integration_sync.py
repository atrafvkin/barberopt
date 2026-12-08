from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import timedelta
from secrets import token_urlsafe
from threading import Barrier

import pytest
from sqlalchemy import func, select

from barberopt.integrations.contracts import SourceReadError, SourceSnapshot
from barberopt.integrations.models import (
    ExternalIdentity,
    ExternalSource,
    ImportRun,
    ServiceReference,
)
from barberopt.integrations.sync import synchronize
from barberopt.integrations.synthetic import SyntheticSource
from barberopt.models import (
    Account,
    Branch,
    Employee,
    EmployeeBranch,
    Organization,
    WorkShift,
)


@dataclass(frozen=True)
class FixedSource:
    snapshot: SourceSnapshot

    def fetch_snapshot(self) -> SourceSnapshot:
        return self.snapshot


class UnavailableSource:
    def fetch_snapshot(self) -> SourceSnapshot:
        raise SourceReadError("source failure details stay private")


@pytest.fixture
def organization_id(session_factory):
    with session_factory.begin() as session:
        organization = Organization(
            slug="import-test", name="Синтетический тест", timezone="Europe/Moscow"
        )
        session.add(organization)
        session.flush()
        return organization.id


def _run(session_factory, organization_id, adapter, *, bindings=None):
    with session_factory.begin() as session:
        run, _ = synchronize(
            session,
            organization_id=organization_id,
            source_key="synthetic-test",
            adapter=adapter,
            bindings=bindings,
        )
        return run.id


def test_demo_import_reuses_the_existing_master_and_branches(session_factory):
    from barberopt.bootstrap import bootstrap_demo
    from barberopt.integrations.demo import import_demo

    with session_factory.begin() as session:
        organization = bootstrap_demo(session, token_urlsafe(24))
        organization_id = organization.id
        account = session.scalar(
            select(Account).where(Account.email == "master@barberopt.test")
        )
        assert account is not None
        employee_id = account.employee_id

    with session_factory.begin() as session:
        run, _ = import_demo(session)
        assert (run.status, run.linked, run.created) == ("success", 3, 5)
    with session_factory.begin() as session:
        repeated, _ = import_demo(session)
        assert (
            repeated.status,
            repeated.created,
            repeated.updated,
            repeated.unchanged,
        ) == (
            "success",
            0,
            0,
            8,
        )
        assert repeated.changes == []

    with session_factory() as session:
        shifts = session.scalars(
            select(WorkShift).where(WorkShift.organization_id == organization_id)
        ).all()
        assert len(shifts) == 2
        assert {shift.employee_id for shift in shifts} == {employee_id}
        assert len({shift.branch_id for shift in shifts}) == 2
        assert session.scalar(select(func.count()).select_from(EmployeeBranch)) == 2
        assert session.scalar(select(func.count()).select_from(Employee)) == 1
        assert session.scalar(select(func.count()).select_from(Branch)) == 2
        assert session.scalar(select(func.count()).select_from(ServiceReference)) == 3


def test_updates_preserve_the_entity_identity_and_record_versions(
    session_factory, organization_id
):
    snapshot = SyntheticSource("Europe/Moscow").fetch_snapshot()
    first_id = _run(session_factory, organization_id, FixedSource(snapshot))
    first_shift = snapshot.shifts[0]
    modified = replace(
        snapshot,
        shifts=(
            replace(first_shift, ends_at=first_shift.ends_at + timedelta(hours=1)),
            snapshot.shifts[1],
        ),
    )
    updated_id = _run(session_factory, organization_id, FixedSource(modified))

    with session_factory() as session:
        first = session.get(ImportRun, first_id)
        updated = session.get(ImportRun, updated_id)
        assert first is not None and updated is not None
        replaced = next(
            change for change in first.changes if change["external_id"] == "shift-1"
        )
        assert (updated.created, updated.updated, updated.unchanged) == (0, 1, 7)
        assert len(updated.changes) == 1
        assert updated.changes[0]["action"] == "updated"
        assert updated.changes[0]["internal_id"] == replaced["internal_id"]
        assert updated.changes[0]["previous_digest"] == replaced["current_digest"]
        assert updated.changes[0]["current_digest"] != replaced["current_digest"]
        shift = session.scalar(
            select(WorkShift).where(WorkShift.ends_at == modified.shifts[0].ends_at)
        )
        assert shift is not None
        assert str(shift.id) == replaced["internal_id"]


def test_empty_snapshot_and_source_errors_keep_previous_data(
    session_factory, organization_id
):
    adapter = SyntheticSource("Europe/Moscow")
    _run(session_factory, organization_id, adapter)
    empty_id = _run(
        session_factory, organization_id, FixedSource(SourceSnapshot((), (), (), ()))
    )
    failed_id = _run(session_factory, organization_id, UnavailableSource())
    snapshot = adapter.fetch_snapshot()
    invalid = replace(snapshot, branches=(snapshot.branches[0],))
    invalid_id = _run(session_factory, organization_id, FixedSource(invalid))

    with session_factory() as session:
        source = session.scalar(select(ExternalSource))
        empty = session.get(ImportRun, empty_id)
        failed = session.get(ImportRun, failed_id)
        invalid_run = session.get(ImportRun, invalid_id)
        assert (
            source is not None
            and empty is not None
            and failed is not None
            and invalid_run is not None
        )
        assert (empty.status, empty.error_code, empty.changes) == ("empty", None, [])
        assert (failed.status, failed.error_code, failed.changes) == (
            "error",
            "source_unavailable",
            [],
        )
        assert (invalid_run.status, invalid_run.error_code) == (
            "error",
            "invalid_snapshot",
        )
        assert source.last_success_at == empty.finished_at
        assert session.scalar(select(func.count()).select_from(ExternalIdentity)) == 8
        assert session.scalar(select(func.count()).select_from(WorkShift)) == 2
        assert session.scalar(select(func.count()).select_from(ImportRun)) == 4


def test_unresolved_binding_rolls_back_entities_but_keeps_attempt(
    session_factory, organization_id
):
    snapshot = SyntheticSource("Europe/Moscow").fetch_snapshot()
    with session_factory.begin() as session:
        other = Organization(
            slug="other-import-test", name="Другая синтетическая организация"
        )
        session.add(other)
        session.flush()
        employee = Employee(
            organization_id=other.id, name="Сотрудник другой организации"
        )
        session.add(employee)
        session.flush()
        foreign_employee = employee.id
    failed_id = _run(
        session_factory,
        organization_id,
        FixedSource(snapshot),
        bindings={("employee", "employee-1"): foreign_employee},
    )
    with session_factory() as session:
        run = session.get(ImportRun, failed_id)
        source = session.scalar(select(ExternalSource))
        assert run is not None and source is not None
        assert (run.status, run.error_code, run.changes) == (
            "error",
            "unresolved_mapping",
            [],
        )
        assert source.last_success_at is None
        assert session.scalar(select(func.count()).select_from(Branch)) == 0
        assert session.scalar(select(func.count()).select_from(ExternalIdentity)) == 0


def test_concurrent_runs_import_the_same_snapshot_once(
    session_factory, organization_id
):
    start = Barrier(2, timeout=10)
    adapter = SyntheticSource("Europe/Moscow")

    def submit():
        start.wait()
        return _run(session_factory, organization_id, adapter)

    with ThreadPoolExecutor(max_workers=2) as executor:
        ids = [executor.submit(submit) for _ in range(2)]
        run_ids = [result.result(timeout=15) for result in ids]

    with session_factory() as session:
        runs = session.scalars(select(ImportRun).where(ImportRun.id.in_(run_ids))).all()
        assert {run.status for run in runs} == {"success"}
        assert sorted((run.created, run.unchanged) for run in runs) == [(0, 8), (8, 0)]
        assert session.scalar(select(func.count()).select_from(ExternalSource)) == 1
        assert session.scalar(select(func.count()).select_from(ExternalIdentity)) == 8
        assert session.scalar(select(func.count()).select_from(WorkShift)) == 2
