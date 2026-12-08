from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from barberopt.integrations.dikidi_control import dispatch, queue
from barberopt.integrations.dikidi_control.models import DikidiConnection, DikidiSyncJob
from barberopt.integrations.dikidi_control.queue import (
    LEASE_TIME,
    MAX_ATTEMPTS,
    QUEUE_TTL,
    Mode,
    Period,
    PeriodBusy,
    claim_next,
    current_claim,
    enqueue,
    enqueue_due,
    has_pending,
    lock_connection,
)
from barberopt.integrations.dikidi_control.worker import CollectionFailure, run_one
from barberopt.integrations.dikidi_data.contracts import (
    DayEvidence,
    Observation,
    Section,
)
from barberopt.integrations.dikidi_data.sync import data_status
from barberopt.organizations.models import Branch, Organization

MORNING = datetime(2030, 1, 15, 5, tzinfo=UTC)
PERIOD = Period(MORNING.date(), MORNING.date())


def empty_observed_visits(claim):
    return Section(
        state="complete",
        evidence=(
            DayEvidence(
                claim.period.start,
                scope_confirmed=True,
                list_complete=True,
                listed_count=0,
            ),
        ),
    )


@pytest.fixture
def connection_id(session_factory: sessionmaker[Session]) -> UUID:
    with session_factory.begin() as session:
        org = Organization(slug="test-org", name="synthetic org")
        session.add(org)
        session.flush()
        branch = Branch(
            organization_id=org.id, code="test-branch", name="synthetic branch"
        )
        session.add(branch)
        session.flush()
        connection = DikidiConnection(
            organization_id=org.id,
            branch_id=branch.id,
            project_id="9001",
            evening_time=time(21, 30),
            created_at=MORNING.replace(hour=4),
        )
        session.add(connection)
        session.flush()
        return connection.id


def put(
    session_factory: sessionmaker[Session],
    connection_id: UUID,
    mode: Mode = Mode.MORNING,
    at: datetime = MORNING,
    allow_auth_retry: bool = False,
) -> UUID:
    with session_factory.begin() as session:
        connection = lock_connection(session, connection_id)
        assert connection is not None
        return enqueue(
            session,
            connection,
            mode=mode,
            period=PERIOD,
            at=at,
            allow_auth_retry=allow_auth_retry,
        ).job.id


def test_schedule_is_once_per_moscow_day(
    session_factory: sessionmaker[Session], connection_id: UUID
) -> None:
    with session_factory.begin() as session:
        assert enqueue_due(session, at=MORNING - timedelta(seconds=1)) == 0
        assert enqueue_due(session, at=MORNING) == 1
        assert enqueue_due(session, at=MORNING) == 0
        assert enqueue_due(session, at=MORNING.replace(hour=18, minute=29)) == 0
        assert enqueue_due(session, at=MORNING.replace(hour=18, minute=30)) == 1
        assert enqueue_due(session, at=MORNING.replace(hour=19)) == 0
        jobs = session.scalars(
            select(DikidiSyncJob).where(DikidiSyncJob.connection_id == connection_id)
        ).all()
        by_mode = {job.mode: job for job in jobs}
        assert by_mode["morning"].start_date == PERIOD.start - timedelta(days=1)
        assert by_mode["evening"].start_date == PERIOD.start
        assert {job.scheduled_date for job in jobs} == {PERIOD.start}


def test_parallel_requests_coalesce_and_branch_is_claimed_once(
    session_factory: sessionmaker[Session], connection_id: UUID
) -> None:
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda _: put(session_factory, connection_id), range(6))
        )
    assert len(set(results)) == 1

    with session_factory.begin() as db:
        claim = claim_next(db, at=MORNING, connection_id=connection_id)
        assert claim is not None
        assert claim.job_id == results[0]

    put(session_factory, connection_id, Mode.EVENING)
    with session_factory.begin() as db:
        assert claim_next(db, at=MORNING, connection_id=connection_id) is None


def test_expired_leases_reclaim_only_to_attempt_limit(
    session_factory: sessionmaker[Session], connection_id: UUID
) -> None:
    job_id = put(session_factory, connection_id)
    expired_at = MORNING + LEASE_TIME + timedelta(seconds=1)
    with session_factory.begin() as session:
        first = claim_next(session, at=MORNING, connection_id=connection_id)
        assert first is not None
    with session_factory.begin() as session:
        second = claim_next(session, at=expired_at, connection_id=connection_id)
        assert second is not None and second.token != first.token
        assert current_claim(session, first, now=lambda: expired_at) is None
    with session_factory.begin() as session:
        third = claim_next(
            session, at=expired_at + LEASE_TIME, connection_id=connection_id
        )
        assert third is not None and third.token != second.token
    with session_factory.begin() as session:
        assert (
            claim_next(
                session, at=expired_at + LEASE_TIME * 2, connection_id=connection_id
            )
            is None
        )
        job = session.get_one(DikidiSyncJob, job_id)
        assert job.status == "error"
        assert job.attempts == MAX_ATTEMPTS
        assert job.error_code == "lease_expired"
        assert (
            len([event for event in job.events if "error_code" in event])
            == MAX_ATTEMPTS
        )


def test_worker_retry_is_delayed_and_does_not_repeat_permanent_errors(
    session_factory: sessionmaker[Session], connection_id: UUID
) -> None:
    put(session_factory, connection_id)

    def timeout(_):
        raise CollectionFailure("timeout")

    first = run_one(session_factory, timeout, now=lambda: MORNING)
    assert first.status == "queued"
    assert first.error_code == "timeout"
    skipped = run_one(
        session_factory, timeout, now=lambda: MORNING + timedelta(seconds=15)
    )
    assert skipped.status == "no_job"

    def permanent(_):
        raise CollectionFailure("layout_changed")

    second = run_one(
        session_factory, permanent, now=lambda: MORNING + timedelta(seconds=30)
    )
    assert second.status == "error"
    assert second.error_code == "layout_changed"


def test_auth_required_pauses_schedule_until_explicit_retry(
    session_factory: sessionmaker[Session], connection_id: UUID
) -> None:
    put(session_factory, connection_id, Mode.EVENING)

    def auth_required(_):
        raise CollectionFailure("auth_required")

    failed = run_one(session_factory, auth_required, now=lambda: MORNING)
    assert failed.status == "auth_required"
    with session_factory.begin() as session:
        assert session.get_one(DikidiConnection, connection_id).authorization_required
        assert enqueue_due(session, at=MORNING.replace(hour=19)) == 0
    assert (
        run_one(session_factory, auth_required, now=lambda: MORNING).status == "no_job"
    )

    put(session_factory, connection_id, Mode.EVENING, allow_auth_retry=True)
    captured_at = datetime.now(UTC)

    def collect(claim):
        return Observation(
            project_id=claim.project_id,
            start_date=claim.period.start,
            end_date=claim.period.end,
            captured_at=captured_at,
            visits=empty_observed_visits(claim),
        )

    result = run_one(session_factory, collect, now=lambda: MORNING)
    assert result.status == "empty"
    with session_factory() as session:
        assert not session.get_one(
            DikidiConnection, connection_id
        ).authorization_required
        job = session.get_one(DikidiSyncJob, result.job_id)
        assert job.import_run_id is not None

    put(session_factory, connection_id, Mode.EVENING)
    failed = run_one(session_factory, auth_required, now=lambda: MORNING)
    assert failed.status == "auth_required"
    with session_factory() as session:
        connection = session.get_one(DikidiConnection, connection_id)
        scope = data_status(
            session,
            organization_id=connection.organization_id,
            branch_id=connection.branch_id,
            project_id=connection.project_id,
            start_date=PERIOD.start,
            end_date=PERIOD.end,
        )
        assert scope["visits"].state == "empty"
        assert scope["visits"].last_complete_at == captured_at


def test_worker_reports_missing_requested_sections(
    session_factory: sessionmaker[Session], connection_id: UUID
) -> None:
    put(session_factory, connection_id)

    def collect(claim):
        return Observation(
            project_id=claim.project_id,
            start_date=claim.period.start,
            end_date=claim.period.end,
            visits=empty_observed_visits(claim),
        )

    result = run_one(session_factory, collect, now=lambda: MORNING)
    assert result.status == "partial"
    assert result.error_code == "incomplete_sections"


def test_due_catches_up_only_latest_slot_after_midnight(
    session_factory: sessionmaker[Session], connection_id: UUID
) -> None:
    restart = MORNING + timedelta(hours=20)
    with session_factory.begin() as session:
        assert enqueue_due(session, at=restart) == 2
        assert enqueue_due(session, at=restart) == 0
        jobs = session.scalars(
            select(DikidiSyncJob).where(DikidiSyncJob.connection_id == connection_id)
        ).all()
        assert {job.mode for job in jobs} == {"morning", "evening"}
        assert {job.scheduled_date for job in jobs} == {PERIOD.start}
        assert all(job.created_at == restart for job in jobs)


def test_overlapping_queued_periods_and_frozen_claim(
    session_factory: sessionmaker[Session], connection_id: UUID
) -> None:
    job_id = put(session_factory, connection_id)
    day = PERIOD.start
    extended = Period(day - timedelta(days=1), day)
    future = Period(day, day + timedelta(days=1))
    disjoint = Period(day + timedelta(days=2), day + timedelta(days=2))
    with session_factory.begin() as session:
        connection = lock_connection(session, connection_id)
        assert connection is not None
        result = enqueue(
            session, connection, mode=Mode.MORNING, period=extended, at=MORNING
        )
        assert not result.created and result.job.id == job_id
        assert result.job.start_date == extended.start
        with pytest.raises(PeriodBusy):
            enqueue(session, connection, mode=Mode.MORNING, period=disjoint, at=MORNING)
        claim = claim_next(session, at=MORNING)
        assert claim is not None and claim.period == extended
        same = enqueue(
            session, connection, mode=Mode.MORNING, period=PERIOD, at=MORNING
        )
        assert same.job.id == job_id
        with pytest.raises(PeriodBusy):
            enqueue(session, connection, mode=Mode.MORNING, period=future, at=MORNING)


def test_expired_paused_job_does_not_run_on_recovery(
    session_factory: sessionmaker[Session], connection_id: UUID
) -> None:
    job_id = put(session_factory, connection_id)
    with session_factory.begin() as session:
        connection = session.get_one(DikidiConnection, connection_id)
        connection.authorization_required = True
    with session_factory.begin() as session:
        assert not has_pending(session, at=MORNING)
        assert has_pending(session, at=MORNING + QUEUE_TTL)
        assert claim_next(session, at=MORNING + QUEUE_TTL) is None
        expired = session.get_one(DikidiSyncJob, job_id)
        assert (expired.status, expired.error_code, expired.attempts) == (
            "error",
            "queue_expired",
            0,
        )


def test_revoked_access_pauses_automatic_work_until_explicit_retry(
    session_factory: sessionmaker[Session], connection_id: UUID
) -> None:
    put(session_factory, connection_id, Mode.EVENING)
    later = MORNING + timedelta(seconds=1)
    pending = put(session_factory, connection_id, Mode.MORNING, at=later)

    def revoked(_):
        raise CollectionFailure("access_denied")

    denied = run_one(session_factory, revoked, now=lambda: MORNING)
    assert (denied.status, denied.error_code) == ("auth_required", "access_denied")
    assert run_one(session_factory, revoked, now=lambda: later).status == "no_job"
    assert (
        put(
            session_factory,
            connection_id,
            Mode.MORNING,
            at=later,
            allow_auth_retry=True,
        )
        == pending
    )

    def valid(claim):
        return Observation(
            project_id=claim.project_id,
            start_date=claim.period.start,
            end_date=claim.period.end,
            visits=empty_observed_visits(claim),
        )

    recovered = run_one(session_factory, valid, now=lambda: later)
    assert recovered.status == "partial"
    with session_factory() as session:
        assert not session.get_one(
            DikidiConnection, connection_id
        ).authorization_required


def test_claim_checked_after_connection_lock(
    session_factory: sessionmaker[Session],
    connection_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    put(session_factory, connection_id)
    now = MORNING
    with session_factory.begin() as session:
        claim = claim_next(session, at=now)
        assert claim is not None

    def lock_then_expire(session, claim_connection_id):
        nonlocal now
        locked = lock_connection(session, claim_connection_id)
        now += LEASE_TIME
        return locked

    monkeypatch.setattr(queue, "lock_connection", lock_then_expire)
    with session_factory.begin() as session:
        assert current_claim(session, claim, now=lambda: now) is None


def test_expired_import_rolls_back_until_fresh_claim(
    session_factory: sessionmaker[Session],
    connection_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from barberopt.integrations.dikidi_data import sync

    job_id = put(session_factory, connection_id, Mode.EVENING)
    now = MORNING
    apply = sync.apply_observation

    def slow_apply(*args, **kwargs):
        nonlocal now
        result = apply(*args, **kwargs)
        now += LEASE_TIME
        return result

    def collect(claim):
        return Observation(
            project_id=claim.project_id,
            start_date=claim.period.start,
            end_date=claim.period.end,
            visits=empty_observed_visits(claim),
        )

    monkeypatch.setattr(sync, "apply_observation", slow_apply)
    result = run_one(session_factory, collect, now=lambda: now)
    assert result.status == "claim_lost"
    with session_factory() as session:
        connection = session.get_one(DikidiConnection, connection_id)
        coverage = data_status(
            session,
            organization_id=connection.organization_id,
            branch_id=connection.branch_id,
            project_id=connection.project_id,
            start_date=PERIOD.start,
            end_date=PERIOD.end,
        )
        assert coverage["visits"].state == "absent"
        assert session.get_one(DikidiSyncJob, job_id).import_run_id is None

    monkeypatch.setattr(sync, "apply_observation", apply)
    recovered = run_one(session_factory, collect, now=lambda: now)
    assert recovered.status == "empty"
    with session_factory() as session:
        original = session.get_one(DikidiSyncJob, job_id)
        assert original.attempts == 2
        assert original.import_run_id is not None


def test_dispatch_claims_ready_work_without_scheduled_reads(
    session_factory: sessionmaker[Session],
    connection_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    at = datetime.now(UTC)
    job_id = put(session_factory, connection_id, Mode.EVENING, at=at)

    def synthetic_child(_profile, target, *, server):
        assert not server

        def collect(claim):
            assert claim.job_id == job_id
            return Observation(
                project_id=claim.project_id,
                start_date=claim.period.start,
                end_date=claim.period.end,
                visits=empty_observed_visits(claim),
            )

        result = run_one(session_factory, collect, connection_id=target)
        return {"status": result.status}

    monkeypatch.setattr(dispatch, "_child_job", synthetic_child)
    assert (
        dispatch.dispatch(
            session_factory,
            profile_dir=tmp_path,
            connection_id=connection_id,
            server=False,
            once=True,
            scheduled=False,
            poll_seconds=15,
            max_jobs=4,
        )
        == 0
    )
    assert capsys.readouterr().out == '{"status": "empty"}\n'
    with session_factory() as session:
        assert session.get_one(DikidiSyncJob, job_id).status == "empty"
        assert not has_pending(session, at=datetime.now(UTC))


def test_dispatch_times_out_and_stops_detached_child(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import subprocess
    import sys

    import psutil

    pidfile = tmp_path / "synthetic-child.pid"
    program = """from pathlib import Path
from subprocess import Popen
from sys import argv, executable
from time import sleep
child = Popen([executable, "-c", "from time import sleep; sleep(30)"], start_new_session=True)
Path(argv[1]).write_text(str(child.pid))
sleep(30)
"""

    def launch_stub(_command, **kwargs):
        return subprocess.Popen([sys.executable, "-c", program, str(pidfile)], **kwargs)

    monkeypatch.setattr(dispatch, "Popen", launch_stub)
    monkeypatch.setattr(dispatch, "JOB_SECONDS", 1)
    monkeypatch.setattr(dispatch, "STOP_SECONDS", 1)
    result = dispatch._child_job(tmp_path, None, server=False)
    assert result == {"status": "worker_timeout"}
    process = int(pidfile.read_text())
    try:
        assert psutil.Process(process).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        pass
