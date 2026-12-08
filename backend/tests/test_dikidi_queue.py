from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time, timedelta
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from barberopt.integrations.dikidi_control.models import DikidiConnection, DikidiSyncJob
from barberopt.integrations.dikidi_control.queue import (
    LEASE_TIME,
    MAX_ATTEMPTS,
    Mode,
    Period,
    claim_next,
    current_claim,
    enqueue,
    enqueue_due,
    lock_connection,
)
from barberopt.integrations.dikidi_control.worker import CollectionFailure, run_one
from barberopt.integrations.dikidi_data.contracts import Observation, Section
from barberopt.integrations.dikidi_data.sync import data_status
from barberopt.organizations.models import Branch, Organization

MORNING = datetime(2030, 1, 15, 5, tzinfo=UTC)
PERIOD = Period(MORNING.date(), MORNING.date())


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
        assert current_claim(session, first, at=expired_at) is None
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
            visits=Section(state="complete"),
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
            visits=Section(state="complete"),
        )

    result = run_one(session_factory, collect, now=lambda: MORNING)
    assert result.status == "partial"
    assert result.error_code == "incomplete_sections"
