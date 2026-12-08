from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from barberopt.integrations.dikidi_control.queue import (
    SYNC_FIELDS,
    Claim,
    claim_next,
    current_claim,
    record_failure,
    record_import,
)

if TYPE_CHECKING:
    from barberopt.integrations.dikidi_data.contracts import Observation

TEMPORARY_ERRORS = {"timeout", "page_unavailable", "profile_busy"}
RECONNECT_ERRORS = {"auth_required", "access_denied"}
WORKER_ERRORS = (
    TEMPORARY_ERRORS
    | RECONNECT_ERRORS
    | {
        "invalid_request",
        "invalid_profile",
        "browser_unavailable",
        "layout_changed",
        "import_failed",
    }
)


class ClaimExpired(Exception):
    """Rollback an observation whose lease expired during the transaction."""


class CollectionFailure(Exception):
    """A safe, finite code for a failed external read."""

    def __init__(self, code: str) -> None:
        self.code = code if code in WORKER_ERRORS else "collection_failed"
        super().__init__(self.code)


@dataclass(frozen=True, slots=True)
class WorkerResult:
    status: str
    job_id: UUID | None = None
    error_code: str | None = None


def _finish_failure(
    session_factory: sessionmaker[Session],
    claim: Claim,
    failure: CollectionFailure,
    now: Callable[[], datetime],
) -> WorkerResult:
    with session_factory.begin() as session:
        current = current_claim(session, claim, now=now)
        if current is None:
            return WorkerResult("claim_lost", claim.job_id)

        connection, job = current
        finished_at = now()
        if job.lease_until is None or finished_at >= job.lease_until:
            return WorkerResult("claim_lost", claim.job_id)
        if not connection.enabled:
            record_failure(job, at=finished_at, code="connection_disabled", retry=False)
            return WorkerResult(job.status, job.id, job.error_code)
        auth_required = failure.code in RECONNECT_ERRORS
        if auth_required:
            connection.authorization_required = True
        record_failure(
            job,
            at=finished_at,
            code=failure.code,
            retry=failure.code in TEMPORARY_ERRORS,
            auth_required=auth_required,
        )
        return WorkerResult(job.status, job.id, job.error_code)


def run_one(
    session_factory: sessionmaker[Session],
    collect: Callable[[Claim], "Observation"],
    *,
    connection_id: UUID | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> WorkerResult:
    from barberopt.integrations.dikidi_data.sync import apply_observation, data_status

    with session_factory.begin() as session:
        claim = claim_next(session, at=now(), connection_id=connection_id)
    if claim is None:
        return WorkerResult("no_job")

    try:
        observation = collect(claim)
    except CollectionFailure as failure:
        return _finish_failure(session_factory, claim, failure, now)
    except Exception:  # noqa: BLE001
        return _finish_failure(
            session_factory, claim, CollectionFailure("unknown"), now
        )

    try:
        with session_factory.begin() as session:
            current = current_claim(session, claim, now=now)
            if current is None:
                return WorkerResult("claim_lost", claim.job_id)
            connection, job = current
            if not connection.enabled:
                record_failure(job, at=now(), code="connection_disabled", retry=False)
                return WorkerResult(job.status, job.id, job.error_code)
            if (
                observation.channel != "browser"
                or observation.project_id != claim.project_id
                or observation.start_date != claim.period.start
                or observation.end_date != claim.period.end
            ):
                record_failure(job, at=now(), code="unexpected_snapshot", retry=False)
                return WorkerResult(job.status, job.id, job.error_code)

            # The lease fences this transaction after collection. A later worker
            # cannot claim the connection while this import is committing.
            connection.authorization_required = False
            scope = {
                "organization_id": claim.organization_id,
                "branch_id": claim.branch_id,
            }
            result = apply_observation(session, **scope, observation=observation)
            status, error_code = result.status, result.error_code
            if status in {"success", "empty"}:
                coverage = data_status(
                    session,
                    **scope,
                    project_id=claim.project_id,
                    start_date=claim.period.start,
                    end_date=claim.period.end,
                )
                if any(
                    result.section_quality.get(section) not in {"complete", "empty"}
                    or any(
                        coverage[section].fields[field].last_complete_at
                        != observation.captured_at
                        for field in SYNC_FIELDS[section]
                    )
                    for section in claim.mode.sections
                ):
                    status, error_code = "partial", "incomplete_sections"
            finished_at = now()
            if job.lease_until is None or finished_at >= job.lease_until:
                raise ClaimExpired()
            record_import(
                job,
                at=finished_at,
                status=status,
                run_id=result.run_id,
                error_code=error_code,
                counts=dict(result.counts),
            )
            return WorkerResult(job.status, job.id, job.error_code)
    except ClaimExpired:
        return WorkerResult("claim_lost", claim.job_id)
    except SQLAlchemyError:
        # A failed transaction leaves both its import and job completion untouched.
        # The next worker can reclaim the job after its bounded lease expires.
        return WorkerResult(
            "database_unavailable", claim.job_id, "database_unavailable"
        )
    except Exception:  # noqa: BLE001
        return _finish_failure(
            session_factory, claim, CollectionFailure("import_failed"), now
        )
