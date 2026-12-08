import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from barberopt.auth.dependencies import CurrentAccount
from barberopt.auth.models import Account, Role
from barberopt.auth.policy import accessible_branch_ids
from barberopt.db import DatabaseSession
from barberopt.errors import APIError, unauthorized
from barberopt.integrations.dikidi_control.models import DikidiConnection, DikidiSyncJob
from barberopt.integrations.dikidi_control.queue import (
    MOSCOW,
    Mode,
    Period,
    PeriodBusy,
    default_period,
    enqueue,
)
from barberopt.integrations.dikidi_data.excel import ExcelImportError, parse_excel
from barberopt.integrations.dikidi_data.metrics import DayMetrics, daily_metrics
from barberopt.integrations.dikidi_data.sync import (
    apply_observation,
    data_status,
)
from barberopt.organizations.models import Branch
from barberopt.staff.models import EmployeeBranch

router = APIRouter(prefix="/integrations/dikidi")
UPLOAD_LIMIT = 8 * 1024 * 1024
HISTORY_LIMIT = 10
FRESH_AGE = {"schedule": timedelta(hours=24), "visits": timedelta(hours=2)}


class DateRangeView(BaseModel):
    start_date: date
    end_date: date


class DataView(BaseModel):
    state: Literal["absent", "partial", "empty", "complete"]
    observed_at: datetime | None
    last_complete_at: datetime | None
    covered_days: int
    requested_days: int
    fresh: bool


class MetricsView(BaseModel):
    metrics: DayMetrics
    journal: DataView


class JobEventView(BaseModel):
    at: datetime
    attempt: int
    status: str
    error_code: str | None = None


class JobView(DateRangeView):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    mode: Mode
    status: str
    attempts: int
    error_code: str | None
    created_at: datetime
    finished_at: datetime | None
    events: list[JobEventView]


class ConnectionView(BaseModel):
    id: UUID
    branch_id: UUID
    branch_name: str
    enabled: bool
    authorization_required: bool
    morning_time: str
    evening_time: str | None
    last_success_at: datetime | None
    schedule: DataView
    visits: DataView
    jobs: list[JobView]


class ControlView(BaseModel):
    period: DateRangeView
    connections: list[ConnectionView]


class SyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Mode
    start_date: date | None = None
    end_date: date | None = None
    only_if_stale: bool = False


class SyncView(BaseModel):
    state: Literal["queued", "coalesced", "fresh"]
    job: JobView | None = None


class ExcelView(BaseModel):
    status: Literal["success", "empty", "partial", "error"]
    error_code: str | None
    run_id: UUID
    counts: dict[str, int]
    section_quality: dict[str, str]


def control_account(account: CurrentAccount) -> Account:
    if account.role not in {Role.OWNER, Role.ADMIN}:
        raise APIError(403, "forbidden", "недостаточно прав")
    return account


ControlAccount = Annotated[Account, Depends(control_account)]


def _period(start: date | None, end: date | None, default: Period) -> Period:
    if start is None and end is None:
        return default
    if start is not None and end is not None:
        try:
            return Period(start, end)
        except ValueError:
            pass
    raise APIError(422, "invalid_period", "укажите период от 1 до 31 дня")


def _connection_scope(account: Account):
    return (
        DikidiConnection.organization_id == account.organization_id,
        DikidiConnection.branch_id.in_(accessible_branch_ids(account)),
    )


def _connection(
    session: Session, account: Account, connection_id: UUID, *, lock: bool = False
) -> DikidiConnection:
    query = select(DikidiConnection).where(
        DikidiConnection.id == connection_id, *_connection_scope(account)
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    connection = session.scalar(query)
    if connection is None:
        raise APIError(404, "connection_not_found", "подключение не найдено")
    return connection


def _ensure_enabled(connection: DikidiConnection) -> None:
    if not connection.enabled:
        raise APIError(409, "connection_disabled", "подключение отключено")


def _data_views(
    session: Session, connection: DikidiConnection, period: Period, at: datetime
) -> dict[str, DataView]:
    statuses = data_status(
        session,
        organization_id=connection.organization_id,
        branch_id=connection.branch_id,
        project_id=connection.project_id,
        start_date=period.start,
        end_date=period.end,
    )
    results = {}
    for kind, max_age in FRESH_AGE.items():
        status = statuses[kind]
        last_complete_at = status.last_complete_at
        results[kind] = DataView(
            state=status.state,
            observed_at=status.observed_at,
            last_complete_at=last_complete_at,
            covered_days=status.covered_days,
            requested_days=status.requested_days,
            fresh=(
                status.state in {"empty", "complete"}
                and last_complete_at is not None
                and at - max_age <= last_complete_at <= at
            ),
        )
    return results


@router.get("/connections")
def connections(
    account: ControlAccount,
    session: DatabaseSession,
    start_date: date | None = None,
    end_date: date | None = None,
) -> ControlView:
    at = datetime.now(UTC)
    today = at.astimezone(MOSCOW).date()
    period = _period(start_date, end_date, Period(today, today))
    rows = session.execute(
        select(DikidiConnection, Branch.name)
        .join(
            Branch,
            (Branch.id == DikidiConnection.branch_id)
            & (Branch.organization_id == DikidiConnection.organization_id),
        )
        .where(*_connection_scope(account))
        .order_by(Branch.name, DikidiConnection.id)
    )
    result = []
    for connection, name in rows:
        last_success = session.scalar(
            select(func.max(DikidiSyncJob.finished_at)).where(
                DikidiSyncJob.connection_id == connection.id,
                DikidiSyncJob.status.in_(("success", "empty")),
            )
        )
        jobs = session.scalars(
            select(DikidiSyncJob)
            .where(DikidiSyncJob.connection_id == connection.id)
            .order_by(
                DikidiSyncJob.status.not_in(("queued", "running")),
                DikidiSyncJob.created_at.desc(),
                DikidiSyncJob.id,
            )
            .limit(HISTORY_LIMIT)
        )
        views = _data_views(session, connection, period, at)
        result.append(
            ConnectionView(
                id=connection.id,
                branch_id=connection.branch_id,
                branch_name=name,
                enabled=connection.enabled,
                authorization_required=connection.authorization_required,
                morning_time=connection.morning_time.isoformat(timespec="minutes"),
                evening_time=connection.evening_time.isoformat(timespec="minutes")
                if connection.evening_time is not None
                else None,
                last_success_at=last_success,
                schedule=views["schedule"],
                visits=views["visits"],
                jobs=[JobView.model_validate(job) for job in jobs],
            )
        )
    return ControlView(
        period=DateRangeView(start_date=period.start, end_date=period.end),
        connections=result,
    )


@router.get("/connections/{connection_id}/metrics")
def employee_metrics(
    connection_id: UUID,
    day: date,
    employee_id: UUID,
    account: ControlAccount,
    session: DatabaseSession,
) -> MetricsView:
    # Browser and Excel imports take this connection lock before applying changes.
    connection = _connection(session, account, connection_id, lock=True)
    membership = session.get(
        EmployeeBranch,
        {
            "organization_id": connection.organization_id,
            "employee_id": employee_id,
            "branch_id": connection.branch_id,
        },
    )
    if membership is None:
        raise APIError(404, "employee_not_found", "сотрудник не найден в филиале")

    metrics = daily_metrics(
        session,
        organization_id=connection.organization_id,
        branch_id=connection.branch_id,
        project_id=connection.project_id,
        employee_id=employee_id,
        day=day,
    )
    journal = _data_views(session, connection, Period(day, day), datetime.now(UTC))[
        "visits"
    ]
    return MetricsView(metrics=metrics, journal=journal)


@router.post("/connections/{connection_id}/sync")
def request_sync(
    connection_id: UUID,
    form: SyncRequest,
    account: ControlAccount,
    session: DatabaseSession,
) -> SyncView:
    connection = _connection(session, account, connection_id, lock=True)
    _ensure_enabled(connection)
    at = datetime.now(UTC)
    period = _period(
        form.start_date,
        form.end_date,
        default_period(form.mode, at.astimezone(MOSCOW).date()),
    )
    if form.only_if_stale and not connection.authorization_required:
        section = "schedule" if form.mode == Mode.MORNING else "visits"
        if _data_views(session, connection, period, at)[section].fresh:
            return SyncView(state="fresh")
    try:
        result = enqueue(
            session,
            connection,
            mode=form.mode,
            period=period,
            at=at,
            allow_auth_retry=True,
        )
    except PeriodBusy:
        raise APIError(
            409, "period_busy", "задача за другой период выполняется"
        ) from None
    view = JobView.model_validate(result.job)
    session.commit()
    return SyncView(state="queued" if result.created else "coalesced", job=view)


async def _read_upload(request: Request) -> bytes:
    media_type = (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    )
    if media_type != "application/octet-stream" or request.headers.get(
        "content-encoding"
    ):
        raise APIError(415, "invalid_content_type", "ожидается исходный файл Excel")
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdigit() or len(length) > 10:
            raise APIError(400, "invalid_content_length", "некорректный размер файла")
        if int(length) > UPLOAD_LIMIT:
            raise APIError(413, "file_too_large", "максимальный размер файла 8 МБ")
    payload = bytearray()
    try:
        async with asyncio.timeout(20):
            async for chunk in request.stream():
                if len(payload) + len(chunk) > UPLOAD_LIMIT:
                    raise APIError(
                        413, "file_too_large", "максимальный размер файла 8 МБ"
                    )
                payload.extend(chunk)
    except TimeoutError:
        raise APIError(408, "upload_timeout", "загрузка файла прервалась") from None
    if not payload:
        raise APIError(422, "empty_file", "файл пуст")
    return bytes(payload)


def _import_excel(
    session: Session,
    account: Account,
    connection_id: UUID,
    project_id: str,
    period: Period,
    file_format: Literal["xls", "xlsx"],
    payload: bytes,
) -> ExcelView:
    try:
        observation = parse_excel(
            payload,
            filename=f"upload.{file_format}",
            project_id=project_id,
            start_date=period.start,
            end_date=period.end,
        )
    except ExcelImportError as error:
        raise APIError(422, error.code, "не удалось прочитать выгрузку Excel") from None
    # Recheck the actor and branch scope after receiving and parsing an upload.
    session.refresh(account)
    if account.disabled_at is not None:
        raise unauthorized()
    control_account(account)
    connection = _connection(session, account, connection_id, lock=True)
    _ensure_enabled(connection)
    if observation.project_id != connection.project_id:
        raise APIError(409, "connection_changed", "подключение изменилось")
    result = apply_observation(
        session,
        organization_id=connection.organization_id,
        branch_id=connection.branch_id,
        observation=observation,
    )
    view = ExcelView(
        status=result.status,
        error_code=result.error_code,
        run_id=result.run_id,
        counts=dict(result.counts),
        section_quality=dict(result.section_quality),
    )
    session.commit()
    return view


@router.post("/connections/{connection_id}/excel")
async def upload_excel(
    connection_id: UUID,
    request: Request,
    account: ControlAccount,
    session: DatabaseSession,
    file_format: Annotated[Literal["xls", "xlsx"], Query(alias="format")],
    start_date: date,
    end_date: date,
) -> ExcelView:
    connection = await run_in_threadpool(_connection, session, account, connection_id)
    _ensure_enabled(connection)
    period = _period(start_date, end_date, Period(start_date, start_date))
    project_id = connection.project_id
    payload = await _read_upload(request)
    return await run_in_threadpool(
        _import_excel,
        session,
        account,
        connection_id,
        project_id,
        period,
        file_format,
        payload,
    )
