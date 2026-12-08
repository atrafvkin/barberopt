from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.orm import Session

from barberopt.integrations.dikidi_control.models import DikidiConnection, DikidiSyncJob

MOSCOW = ZoneInfo("Europe/Moscow")
MAX_ATTEMPTS = 3
LEASE_TIME = timedelta(minutes=6)
QUEUE_TTL = timedelta(hours=24)
ACTIVE_STATUSES = ("queued", "running")
SYNC_FIELDS = {
    "employees": ("list", "details"),
    "schedule": ("list", "details"),
    "services": ("list", "details"),
    "visits": ("local", "details", "statuses"),
}


class Mode(StrEnum):
    MORNING = "morning"
    EVENING = "evening"

    @property
    def sections(self) -> tuple[str, ...]:
        if self == Mode.MORNING:
            return ("schedule", "employees", "services", "visits")
        return ("visits",)


@dataclass(frozen=True, slots=True)
class Period:
    start: date
    end: date

    def __post_init__(self) -> None:
        if not 0 <= (self.end - self.start).days < 31:
            raise ValueError("the period must contain from 1 to 31 days")

    def contains(self, other: "Period") -> bool:
        return self.start <= other.start and self.end >= other.end

    def overlaps(self, other: "Period") -> bool:
        return self.start <= other.end and other.start <= self.end


@dataclass(frozen=True, slots=True)
class Enqueued:
    job: DikidiSyncJob
    created: bool


@dataclass(frozen=True, slots=True)
class Claim:
    job_id: UUID
    connection_id: UUID
    organization_id: UUID
    branch_id: UUID
    project_id: str
    mode: Mode
    period: Period
    token: UUID


class PeriodBusy(Exception):
    """The branch already has time-sensitive work for a different date window."""


def default_period(mode: Mode, day: date) -> Period:
    start = day - timedelta(days=1) if mode == Mode.MORNING else day
    return Period(start, day)


def lock_connection(session: Session, connection_id: UUID) -> DikidiConnection | None:
    return session.scalar(
        select(DikidiConnection)
        .where(DikidiConnection.id == connection_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def enqueue(
    session: Session,
    connection: DikidiConnection,
    *,
    mode: Mode,
    period: Period,
    at: datetime,
    scheduled_date: date | None = None,
    allow_auth_retry: bool = False,
) -> Enqueued:
    # The caller locks the connection before checking or changing its jobs.
    if scheduled_date is not None:
        existing = session.scalar(
            select(DikidiSyncJob).where(
                DikidiSyncJob.connection_id == connection.id,
                DikidiSyncJob.mode == mode,
                DikidiSyncJob.scheduled_date == scheduled_date,
            )
        )
        if existing is not None:
            return Enqueued(existing, False)

    active = session.scalar(
        select(DikidiSyncJob).where(
            DikidiSyncJob.connection_id == connection.id,
            DikidiSyncJob.mode == mode,
            DikidiSyncJob.status.in_(ACTIVE_STATUSES),
        )
    )
    if active is not None and active.status == "queued" and _expired(active, at):
        record_failure(active, at=at, code="queue_expired", retry=False)
        session.flush()
        active = None
    if active is not None:
        if scheduled_date is not None and active.status == "running":
            raise PeriodBusy()
        active_period = Period(active.start_date, active.end_date)
        if not active_period.contains(period):
            if active.status == "running" or not active_period.overlaps(period):
                raise PeriodBusy()
            start = min(active.start_date, period.start)
            end = max(active.end_date, period.end)
            if (end - start).days >= 31:
                raise PeriodBusy()
            active.start_date, active.end_date = start, end
        if scheduled_date is not None and (
            active.scheduled_date is None or active.scheduled_date < scheduled_date
        ):
            active.scheduled_date = scheduled_date
        if allow_auth_retry:
            active.allow_auth_retry = True
        session.flush()
        return Enqueued(active, False)

    job = DikidiSyncJob(
        connection_id=connection.id,
        mode=mode,
        start_date=period.start,
        end_date=period.end,
        scheduled_date=scheduled_date,
        status="queued",
        created_at=at,
        available_at=at,
        allow_auth_retry=allow_auth_retry,
    )
    session.add(job)
    session.flush()
    return Enqueued(job, True)


def enqueue_due(session: Session, *, at: datetime) -> int:
    local = at.astimezone(MOSCOW)
    day = local.date()
    connections = session.scalars(
        select(DikidiConnection)
        .where(
            DikidiConnection.enabled.is_(True),
            DikidiConnection.authorization_required.is_(False),
        )
        .order_by(DikidiConnection.id)
        .with_for_update(skip_locked=True)
    )
    created = 0
    for connection in connections:
        for mode, clock in (
            (Mode.MORNING, connection.morning_time),
            (Mode.EVENING, connection.evening_time),
        ):
            if clock is None:
                continue
            # Only the most recent slot is eligible for catch-up. Do not fetch
            # a scheduled day from before the connection was configured.
            due_day = day if local.time() >= clock else day - timedelta(days=1)
            if due_day < connection.created_at.astimezone(MOSCOW).date():
                continue
            try:
                result = enqueue(
                    session,
                    connection,
                    mode=mode,
                    period=default_period(mode, due_day),
                    at=at,
                    scheduled_date=due_day,
                )
            except PeriodBusy:
                continue
            created += result.created
    return created


def _expired(job: DikidiSyncJob, at: datetime) -> bool:
    return job.created_at + QUEUE_TTL <= at


def _available(at: datetime):
    return or_(
        and_(DikidiSyncJob.status == "queued", DikidiSyncJob.available_at <= at),
        and_(DikidiSyncJob.status == "running", DikidiSyncJob.lease_until <= at),
    )


def _record_event(
    job: DikidiSyncJob,
    status: str,
    at: datetime,
    error_code: str | None = None,
) -> None:
    event: dict[str, str | int] = {
        "attempt": job.attempts,
        "status": status,
        "at": at.isoformat(),
    }
    if error_code is not None:
        event["error_code"] = error_code
    job.events = [*job.events, event]


def _eligible_connections(at: datetime, connection_id: UUID | None):
    eligible = exists(
        select(DikidiSyncJob.id).where(
            DikidiSyncJob.connection_id == DikidiConnection.id,
            _available(at),
            or_(
                DikidiConnection.authorization_required.is_(False),
                DikidiSyncJob.allow_auth_retry.is_(True),
                DikidiSyncJob.status == "running",
                DikidiSyncJob.created_at <= at - QUEUE_TTL,
            ),
        )
    )
    running = exists(
        select(DikidiSyncJob.id).where(
            DikidiSyncJob.connection_id == DikidiConnection.id,
            DikidiSyncJob.status == "running",
            DikidiSyncJob.lease_until > at,
        )
    )
    query = select(DikidiConnection).where(
        DikidiConnection.enabled.is_(True),
        eligible,
        ~running,
    )
    if connection_id is not None:
        query = query.where(DikidiConnection.id == connection_id)
    return query


def has_pending(
    session: Session, *, at: datetime, connection_id: UUID | None = None
) -> bool:
    return bool(
        session.scalar(select(_eligible_connections(at, connection_id).exists()))
    )


def claim_next(
    session: Session, *, at: datetime, connection_id: UUID | None = None
) -> Claim | None:
    query = (
        _eligible_connections(at, connection_id)
        .order_by(DikidiConnection.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    while (connection := session.scalar(query)) is not None:
        # Recheck after the branch lock to fence jobs selected concurrently.
        branch_jobs = select(DikidiSyncJob).where(
            DikidiSyncJob.connection_id == connection.id
        )
        live_job = branch_jobs.where(
            DikidiSyncJob.status == "running", DikidiSyncJob.lease_until > at
        )
        if not connection.enabled or session.scalar(select(live_job.exists())):
            continue

        available = branch_jobs.where(_available(at))
        if connection.authorization_required:
            available = available.where(
                or_(
                    DikidiSyncJob.allow_auth_retry.is_(True),
                    DikidiSyncJob.status == "running",
                    DikidiSyncJob.created_at <= at - QUEUE_TTL,
                )
            )
        jobs = session.scalars(
            available.order_by(
                (DikidiSyncJob.status != "running"),
                DikidiSyncJob.available_at,
                DikidiSyncJob.id,
            )
        )
        for job in jobs:
            if _expired(job, at):
                record_failure(job, at=at, code="queue_expired", retry=False)
                continue
            if job.status == "running":
                record_failure(
                    job, at=at, code="lease_expired", retry=True, immediate=True
                )
                if job.status != "queued":
                    continue
            if connection.authorization_required and not job.allow_auth_retry:
                continue

            job.status = "running"
            job.attempts += 1
            job.error_code = None
            job.lease_token = uuid4()
            job.lease_until = at + LEASE_TIME
            _record_event(job, "running", at)
            session.flush()
            return Claim(
                job.id,
                connection.id,
                connection.organization_id,
                connection.branch_id,
                connection.project_id,
                Mode(job.mode),
                Period(job.start_date, job.end_date),
                job.lease_token,
            )
        session.flush()
    return None


def current_claim(
    session: Session, claim: Claim, *, now: Callable[[], datetime]
) -> tuple[DikidiConnection, DikidiSyncJob] | None:
    connection = lock_connection(session, claim.connection_id)
    if connection is None:
        return None
    # A previous import or configuration change can hold this row lock.
    # Measure after waiting so a finishing worker cannot use an expired claim.
    at = now()
    job = session.scalar(
        select(DikidiSyncJob)
        .where(
            DikidiSyncJob.id == claim.job_id,
            DikidiSyncJob.connection_id == connection.id,
            DikidiSyncJob.status == "running",
            DikidiSyncJob.lease_token == claim.token,
            DikidiSyncJob.lease_until > at,
        )
        .execution_options(populate_existing=True)
    )
    if job is None:
        return None
    return connection, job


def record_failure(
    job: DikidiSyncJob,
    *,
    at: datetime,
    code: str,
    retry: bool,
    auth_required: bool = False,
    immediate: bool = False,
) -> None:
    job.lease_until = None
    job.lease_token = None
    job.error_code = code
    if retry and job.attempts < MAX_ATTEMPTS:
        job.status = "queued"
        job.available_at = at + timedelta(seconds=0 if immediate else 30 * job.attempts)
        _record_event(job, "retry", at, code)
        return
    job.status = "auth_required" if auth_required else "error"
    job.finished_at = at
    _record_event(job, job.status, at, code)


def record_import(
    job: DikidiSyncJob,
    *,
    at: datetime,
    status: str,
    run_id: UUID,
    error_code: str | None,
    counts: dict[str, int],
) -> None:
    job.status = status
    job.finished_at = at
    job.lease_until = None
    job.lease_token = None
    job.import_run_id = run_id
    job.error_code = error_code
    job.counts = counts
    _record_event(job, status, at, error_code)
