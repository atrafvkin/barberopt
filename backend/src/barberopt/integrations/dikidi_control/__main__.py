import argparse
import json
import re
from dataclasses import asdict
from datetime import UTC, date, datetime, time
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from barberopt.config import Settings
from barberopt.db import create_database_engine
from barberopt.integrations.dikidi_control.dispatch import POLL_SECONDS, dispatch
from barberopt.integrations.dikidi_control.models import DikidiConnection, DikidiSyncJob
from barberopt.integrations.dikidi_control.queue import (
    ACTIVE_STATUSES,
    MOSCOW,
    Claim,
    Mode,
    Period,
    PeriodBusy,
    default_period,
    enqueue,
    enqueue_due,
    lock_connection,
    record_failure,
)
from barberopt.integrations.dikidi_control.worker import CollectionFailure, run_one
from barberopt.integrations.dikidi_data.catalog import CATEGORIES
from barberopt.integrations.dikidi_data.normalize import InvalidObservation
from barberopt.integrations.dikidi_data.sync import bind_employee, set_service_category
from barberopt.organizations.models import Branch


class LocalControlError(Exception):
    """The local operator supplied unsupported options."""


def parse_project(value: str) -> str:
    if re.fullmatch(r"[1-9][0-9]{0,19}", value) is None:
        raise argparse.ArgumentTypeError("укажите числовой идентификатор проекта")
    return value


def parse_clock(value: str) -> time:
    if re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value) is None:
        raise argparse.ArgumentTypeError("укажите время в формате ЧЧ:ММ")
    return time.fromisoformat(value)


def parse_evening(value: str) -> time | None:
    return None if value == "off" else parse_clock(value)


def options() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="локальное управление DIKIDI")
    commands = parser.add_subparsers(dest="command", required=True)

    configure = commands.add_parser("configure", help="привязать проект к филиалу")
    configure.add_argument("--branch-id", required=True, type=UUID)
    configure.add_argument("--project-id", required=True, type=parse_project)
    configure.add_argument("--morning", type=parse_clock, default=argparse.SUPPRESS)
    configure.add_argument("--evening", type=parse_evening, default=argparse.SUPPRESS)
    configure.add_argument(
        "--enabled", action=argparse.BooleanOptionalAction, default=None
    )

    manual = commands.add_parser("enqueue", help="поставить задачу вручную")
    manual.add_argument("--connection-id", required=True, type=UUID)
    manual.add_argument("--mode", required=True, choices=list(Mode), type=Mode)
    manual.add_argument("--start", type=date.fromisoformat)
    manual.add_argument("--end", type=date.fromisoformat)

    bind = commands.add_parser("bind-employee", help="подтвердить привязку сотрудника")
    bind.add_argument("--connection-id", required=True, type=UUID)
    bind.add_argument("--external-employee-id", required=True)
    bind.add_argument("--employee-id", required=True, type=UUID)
    bind.add_argument("--excel-header", help="явно сопоставить заголовок колонки Excel")

    mapping = commands.add_parser("map-service", help="сопоставить категорию услуги")
    mapping.add_argument("--connection-id", required=True, type=UUID)
    mapping.add_argument("--category", required=True, choices=sorted(CATEGORIES))
    match = mapping.add_mutually_exclusive_group(required=True)
    match.add_argument("--external-id")
    match.add_argument("--name")

    commands.add_parser("schedule", help="поставить последние наступившие задачи")

    worker = commands.add_parser("run-once", help="провести одну задачу и завершиться")
    daemon = commands.add_parser(
        "dispatch", help="обрабатывать очередь без простоя браузера"
    )
    for command in (worker, daemon):
        command.add_argument("--connection-id", type=UUID)
        command.add_argument("--profile-dir", required=True, type=Path)
        command.add_argument("--allow-server", action="store_true")
    daemon.add_argument(
        "--poll-seconds", type=int, default=POLL_SECONDS, metavar="5–60"
    )
    daemon.add_argument("--max-jobs", type=int, default=4, choices=range(1, 9))
    daemon.add_argument("--once", action="store_true")
    daemon.add_argument("--enqueue-scheduled", action="store_true")
    return parser


def configure_connection(session: Session, args: argparse.Namespace) -> dict[str, str]:
    branch = session.get(Branch, args.branch_id)
    if branch is None:
        raise LocalControlError("филиал не найден")

    connection = session.scalar(
        select(DikidiConnection)
        .where(
            DikidiConnection.branch_id == branch.id,
            DikidiConnection.organization_id == branch.organization_id,
        )
        .with_for_update()
    )
    if connection is None:
        connection = DikidiConnection(
            branch_id=branch.id,
            organization_id=branch.organization_id,
            project_id=args.project_id,
        )
        session.add(connection)
    elif connection.project_id != args.project_id:
        raise LocalControlError("у филиала уже есть привязка к другому проекту")

    if hasattr(args, "morning"):
        connection.morning_time = args.morning
    if hasattr(args, "evening"):
        connection.evening_time = args.evening
    if args.enabled is not None:
        connection.enabled = args.enabled
    session.flush()
    if args.enabled is False:
        at = datetime.now(UTC)
        active = session.scalars(
            select(DikidiSyncJob).where(
                DikidiSyncJob.connection_id == connection.id,
                DikidiSyncJob.status.in_(ACTIVE_STATUSES),
            )
        )
        for job in active:
            record_failure(job, at=at, code="connection_disabled", retry=False)
    return {"connection_id": str(connection.id)}


def enqueue_manually(session: Session, args: argparse.Namespace) -> dict[str, object]:
    at = datetime.now(UTC)
    connection = lock_connection(session, args.connection_id)
    if connection is None or not connection.enabled:
        raise LocalControlError("подключение недоступно")
    if (args.start is None) != (args.end is None):
        raise LocalControlError("укажите обе границы периода")
    try:
        period = (
            default_period(args.mode, at.astimezone(MOSCOW).date())
            if args.start is None
            else Period(args.start, args.end)
        )
        result = enqueue(
            session,
            connection,
            mode=args.mode,
            period=period,
            at=at,
            allow_auth_retry=connection.authorization_required,
        )
    except ValueError:
        raise LocalControlError("укажите период от 1 до 31 дня") from None
    except PeriodBusy:
        raise LocalControlError("задача за другой период выполняется") from None
    return {"job_id": str(result.job.id), "coalesced": not result.created}


def configure_mapping(session: Session, args: argparse.Namespace) -> dict[str, str]:
    connection = lock_connection(session, args.connection_id)
    if connection is None:
        raise LocalControlError("подключение недоступно")

    scope = {
        "organization_id": connection.organization_id,
        "branch_id": connection.branch_id,
        "project_id": connection.project_id,
    }
    if args.command == "bind-employee":
        bind_employee(
            session,
            **scope,
            employee_external_id=args.external_employee_id,
            employee_id=args.employee_id,
            excel_header=args.excel_header,
        )
        status = "employee_bound"
    else:
        set_service_category(
            session,
            **scope,
            external_id=args.external_id,
            name=args.name,
            category=args.category,
        )
        status = "service_mapped"
    return {"connection_id": str(connection.id), "status": status}


def execute_browser_job(
    session_factory: sessionmaker[Session], args: argparse.Namespace
) -> tuple[dict[str, object], int]:
    from barberopt.integrations.dikidi_browser import (
        BrowserWorkerError,
        collect_measured,
    )

    metrics: dict[str, int | float] | None = None

    def collect(claim: Claim):
        nonlocal metrics
        try:
            result = collect_measured(
                project_id=claim.project_id,
                start_date=claim.period.start,
                end_date=claim.period.end,
                sections=claim.mode.sections,
                profile_dir=args.profile_dir,
            )
        except BrowserWorkerError as error:
            raise CollectionFailure(error.code) from None
        metrics = asdict(result.metrics)
        return result.observation

    result = run_one(session_factory, collect, connection_id=args.connection_id)
    output = asdict(result)
    if metrics is not None:
        output["metrics"] = metrics
    exit_code = 0 if result.status in {"no_job", "success", "empty", "partial"} else 1
    return output, exit_code


def main() -> int:
    parser = options()
    args = parser.parse_args()
    try:
        settings = Settings()
    except ValidationError:
        parser.exit(2, "проверьте локальные настройки BARBEROPT_\n")
    url = settings.database_url.get_secret_value()
    local = settings.environment == "local" and make_url(url).host in {
        "127.0.0.1",
        "localhost",
        "::1",
    }
    server_worker = (
        settings.environment == "production"
        and args.command in {"run-once", "dispatch"}
        and args.allow_server
    )
    if not local and not server_worker:
        parser.exit(2, "для этой команды требуется локальная база PostgreSQL\n")
    if args.command == "dispatch" and not 5 <= args.poll_seconds <= 60:
        parser.exit(2, "интервал проверки очереди должен быть от 5 до 60 секунд\n")
    if args.command == "dispatch" and args.enqueue_scheduled and args.connection_id:
        parser.exit(2, "планировщик запускается для всех подключений\n")
    engine = create_database_engine(url)
    try:
        session_factory = sessionmaker(engine, expire_on_commit=False)
        if args.command == "dispatch":
            return dispatch(
                session_factory,
                profile_dir=args.profile_dir,
                connection_id=args.connection_id,
                server=server_worker,
                once=args.once,
                scheduled=args.enqueue_scheduled,
                poll_seconds=args.poll_seconds,
                max_jobs=args.max_jobs,
            )
        if args.command == "run-once":
            output, exit_code = execute_browser_job(session_factory, args)
        else:
            exit_code = 0
            with session_factory.begin() as session:
                if args.command == "configure":
                    output = configure_connection(session, args)
                elif args.command == "enqueue":
                    output = enqueue_manually(session, args)
                elif args.command in {"bind-employee", "map-service"}:
                    output = configure_mapping(session, args)
                else:
                    output = {
                        "scheduled_jobs": enqueue_due(session, at=datetime.now(UTC))
                    }
    except LocalControlError as error:
        parser.exit(2, str(error) + "\n")
    except InvalidObservation as error:
        message = {
            "employee_mapping_conflict": "сопоставление конфликтует с существующей привязкой",
            "scope_conflict": "проект уже привязан к другому филиалу",
            "invalid_employee": "сотрудник не найден в организации",
            "invalid_identifier": "недопустимый внешний идентификатор",
            "invalid_text": "недопустимое название или заголовок",
            "excel_employee_alias_conflict": "заголовок конфликтует с существующей привязкой",
        }.get(error.code, "не удалось сохранить сопоставление")
        parser.exit(2, message + "\n")
    except SQLAlchemyError:
        parser.exit(2, "не удалось изменить очередь. проверьте PostgreSQL и миграции\n")
    except ImportError:
        parser.exit(2, "браузерный модуль недоступен в текущем окружении\n")
    finally:
        engine.dispose()

    print(json.dumps(output, default=str, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
