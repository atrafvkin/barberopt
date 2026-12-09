from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from conftest import ALEMBIC_INI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, Role
from barberopt.auth.security import password_hasher
from barberopt.bootstrap import DEMO_ACCOUNTS, bootstrap_demo
from barberopt.config import Settings
from barberopt.db import create_database_engine
from barberopt.integrations.dikidi_data.contracts import (
    Interval,
    Observation,
    ScheduleDay,
    Section,
)
from barberopt.integrations.dikidi_data.sync import apply_observation, bind_employee
from barberopt.inventory.configuration import create_location, set_chair_preference
from barberopt.inventory.models import InventoryMovement
from barberopt.main import create_app
from barberopt.organizations.models import Branch
from barberopt.scheduling import workday as attendance
from barberopt.scheduling import workday_api
from barberopt.scheduling.models import WorkShift
from barberopt.scheduling.workday_models import (
    Workday,
    WorkdayCheckinRequest,
    WorkdayCorrection,
)
from barberopt.staff.models import Employee, EmployeeBranch

API = "/api/v1/workdays"
MUTATION = {"X-Barberopt-Request": "1"}
OTHER_MASTER = "workday-other-master@barberopt.test"
START = datetime(2026, 3, 10, 9, tzinfo=UTC)


@dataclass(frozen=True)
class Workplace:
    organization_id: UUID
    employee_id: UUID
    first: UUID
    second: UUID
    password: str = field(repr=False)


@pytest.fixture
def workplace(session_factory) -> Workplace:
    password = token_urlsafe(27)
    with session_factory.begin() as session:
        org = bootstrap_demo(session, password)
        first, second = session.scalars(
            select(Branch).where(Branch.organization_id == org.id).order_by(Branch.code)
        ).all()
        employee_id = session.scalar(
            select(Account.employee_id).where(
                Account.organization_id == org.id, Account.role == Role.MASTER
            )
        )
        other = Employee(organization_id=org.id, name="Учебный мастер")
        session.add(other)
        session.flush()
        session.add_all(
            [
                EmployeeBranch(
                    organization_id=org.id, employee_id=other.id, branch_id=first.id
                ),
                Account(
                    organization_id=org.id,
                    employee_id=other.id,
                    role=Role.MASTER,
                    email=OTHER_MASTER,
                    password_hash=password_hasher.hash(password),
                ),
            ]
        )
        return Workplace(org.id, employee_id, first.id, second.id, password)


@pytest.fixture
def app(postgres_url):
    return create_app(Settings(database_url=postgres_url, environment="local"))


@pytest.fixture
def client(app):
    with TestClient(app, headers=MUTATION) as application:
        yield application


def login(client, workplace, role=Role.MASTER, *, email=None):
    client.cookies.clear()
    result = client.post(
        "/api/v1/auth/login",
        json={"email": email or DEMO_ACCOUNTS[role], "password": workplace.password},
    )
    assert result.status_code == 200


def plan(session, workplace, branch_id, starts, ends):
    item = WorkShift(
        organization_id=workplace.organization_id,
        employee_id=workplace.employee_id,
        branch_id=branch_id,
        starts_at=starts,
        ends_at=ends,
    )
    session.add(item)
    session.flush()
    return item.id


def checkin_request(branch_id, plan_id=None):
    return {
        "branch_id": str(branch_id),
        "request_id": str(uuid4()),
        "work_shift_id": None if plan_id is None else str(plan_id),
    }


def timestamp(value):
    return datetime.fromisoformat(value)


def test_known_plan_replay_and_two_shifts_in_one_day(
    client, workplace, monkeypatch, session_factory
):
    clock = [START]
    monkeypatch.setattr(attendance, "utc_now", lambda: clock[0])
    with session_factory.begin() as session:
        morning = plan(
            session, workplace, workplace.first, START, START + timedelta(hours=2)
        )
        evening = plan(
            session,
            workplace,
            workplace.first,
            START + timedelta(hours=4),
            START + timedelta(hours=6),
        )
    login(client, workplace)
    request = checkin_request(workplace.first)
    bad = client.post(
        f"{API}/check-in", json={**request, "checked_in_at": START.isoformat()}
    )
    assert bad.status_code == 422
    entered = client.post(f"{API}/check-in", json=request)
    assert entered.status_code == 200, entered.json()
    first = entered.json()
    assert first["work_shift_id"] == str(morning)
    assert first["plan_status"] == "known" and first["violations"] == []
    assert timestamp(first["checked_in_at"]) == START
    assert first["chair_id"] is None and first["badge_reminder"]
    assert client.post(f"{API}/check-in", json=request).json() == first

    alias = checkin_request(workplace.first, morning)
    assert client.post(f"{API}/check-in", json=alias).json() == first
    conflict = client.post(
        f"{API}/check-in", json={**request, "branch_id": str(workplace.second)}
    )
    assert (
        conflict.status_code == 409
        and conflict.json()["error"]["code"] == "workday_request_conflict"
    )
    overlap = client.post(f"{API}/check-in", json=checkin_request(workplace.second))
    assert (
        overlap.status_code == 409
        and overlap.json()["error"]["code"] == "workday_already_active"
    )
    assert (
        client.post(
            f"{API}/check-in", json=checkin_request(workplace.first, evening)
        ).status_code
        == 409
    )

    clock[0] += timedelta(hours=2)
    finish = f"{API}/{first['id']}/finish"
    finished = client.post(finish).json()
    assert finished["status"] == "ended" and timestamp(finished["ended_at"]) == clock[0]
    assert (
        not finished["badge_reminder"]
        and finished["violations"] == []
        and finished["corrections"] == []
    )
    assert client.post(f"{API}/{first['id']}/badge").status_code == 409
    clock[0] = START + timedelta(hours=4, minutes=5)
    assert client.post(finish).json()["ended_at"] == finished["ended_at"]
    assert client.post(f"{API}/check-in", json=alias).json()["id"] == first["id"]
    assert (
        client.post(
            f"{API}/check-in", json=checkin_request(workplace.first, morning)
        ).json()["id"]
        == first["id"]
    )

    second = client.post(
        f"{API}/check-in", json=checkin_request(workplace.first)
    ).json()
    assert second["id"] != first["id"] and second["work_shift_id"] == str(evening)
    assert len(second["violations"]) == 1
    late = second["violations"][0]
    assert (late["kind"], late["status"], late["late_seconds"]) == (
        "late",
        "pending",
        300,
    )
    assert second["corrections"] == []
    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Workday)) == 2
        assert (
            session.scalar(select(func.count()).select_from(WorkdayCheckinRequest)) == 4
        )


def test_unknown_plan_is_reviewed_with_scoped_evidence_and_keeps_snapshot(
    client, workplace, monkeypatch, session_factory
):
    # 23:45 in the organization. A plan starting at 01:00 local belongs to tomorrow.
    clock = [datetime(2026, 3, 10, 20, 45, tzinfo=UTC)]
    monkeypatch.setattr(attendance, "utc_now", lambda: clock[0])
    login(client, workplace)
    with session_factory.begin() as session:
        tomorrow = plan(
            session,
            workplace,
            workplace.first,
            clock[0] + timedelta(hours=1, minutes=15),
            clock[0] + timedelta(hours=2),
        )
        foreign = plan(
            session,
            workplace,
            workplace.second,
            clock[0],
            clock[0] + timedelta(hours=2),
        )
    first = client.post(f"{API}/check-in", json=checkin_request(workplace.first)).json()
    link = f"{API}/{first['id']}"
    assert first["work_shift_id"] is None and first["planned_starts_at"] is None
    assert first["plan_status"] == "unresolved" and first["violations"] == []
    clock[0] += timedelta(minutes=10)
    assert client.post(f"{link}/finish").status_code == 200
    with session_factory.begin() as session:
        late_plan = plan(
            session, workplace, workplace.first, clock[0] - timedelta(hours=1), clock[0]
        )
    review = {"work_shift_id": str(late_plan), "reason": "План сверили с графиком"}
    assert client.post(f"{link}/plan/review", json=review).status_code == 403
    login(client, workplace, Role.ADMIN)
    assert (
        client.post(
            f"{link}/violations/late/review",
            json={"decision": "confirm", "reason": "Проверка"},
        ).status_code
        == 409
    )
    for rejected in (foreign, tomorrow):
        assert (
            client.post(
                f"{link}/plan/review", json={**review, "work_shift_id": str(rejected)}
            ).status_code
            == 404
        )
    resolved = client.post(f"{link}/plan/review", json=review)
    assert resolved.status_code == 200, resolved.json()
    snapshot = resolved.json()
    assert snapshot["plan_status"] == "known" and snapshot["work_shift_id"] == str(
        late_plan
    )
    assert snapshot["plan_resolution_reason"] == review["reason"]
    assert snapshot["plan_resolved_by_account_id"] is not None
    assert snapshot["violations"][0]["late_seconds"] == 50 * 60
    assert (
        snapshot["violations"][0]["status"] == "pending"
        and snapshot["corrections"] == []
    )

    with session_factory.begin() as session:
        schedule = session.get_one(WorkShift, late_plan)
        schedule.cancelled_at = clock[0] + timedelta(minutes=5)
        schedule.starts_at += timedelta(minutes=20)
    assert client.get(link).json() == snapshot
    assert client.post(f"{link}/plan/review", json=review).json() == snapshot


def test_violation_review_history_scope_and_no_badge_adjustment(
    client, workplace, monkeypatch, session_factory
):
    clock = [START + timedelta(minutes=15)]
    monkeypatch.setattr(attendance, "utc_now", lambda: clock[0])
    with session_factory.begin() as session:
        plan(session, workplace, workplace.first, START, START + timedelta(hours=1))
    login(client, workplace)
    early = client.post(f"{API}/check-in", json=checkin_request(workplace.first)).json()
    path = f"{API}/{early['id']}"
    approve = {"decision": "confirm", "reason": "Факт проверен"}
    assert (
        client.post(f"{path}/violations/late/review", json=approve).status_code == 403
    )
    login(client, workplace, email=OTHER_MASTER)
    assert client.get(path).status_code == 404
    for action in ("badge", "finish"):
        assert client.post(f"{path}/{action}").status_code == 404

    login(client, workplace, Role.ADMIN)
    assert (
        client.post(
            f"{API}/check-in", json=checkin_request(workplace.first)
        ).status_code
        == 403
    )
    restored = client.post(f"{path}/violations/late/review", json=approve).json()
    proposal = restored["corrections"][0]
    assert proposal["amount_kopecks"] == 20_000 and proposal["status"] == "proposed"
    assert (
        restored["violations"][0]["confirmed_by_account_id"]
        == proposal["proposed_by_account_id"]
    )
    assert (
        client.post(f"{path}/violations/late/review", json=approve).json() == restored
    )
    badge = client.post(f"{path}/violations/badge/review", json=approve).json()
    assert (
        badge["violations"][0]["kind"] == "badge"
        and badge["violations"][0]["basis"] == "staff_review"
    )
    assert badge["corrections"] == [proposal]

    login(client, workplace, Role.OWNER)
    clock[0] += timedelta(minutes=1)
    cancellation = {"decision": "cancel", "reason": "Проверка уточнена"}
    ended = client.post(f"{path}/violations/late/review", json=cancellation).json()
    voided = ended["corrections"][0]
    assert voided["id"] == proposal["id"] and voided["status"] == "cancelled"
    assert voided["proposed_at"] == proposal["proposed_at"]
    assert voided["cancelled_by_account_id"] != proposal["proposed_by_account_id"]
    assert voided["cancellation_reason"] == cancellation["reason"]
    assert ended["violations"][1]["confirmation_reason"] == approve["reason"]
    assert (
        client.post(f"{path}/violations/late/review", json=approve).status_code == 409
    )
    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(WorkdayCorrection)) == 1
        assert session.scalar(select(func.count()).select_from(InventoryMovement)) == 0


def test_chair_hint_badge_and_second_branch_memberships(
    client, workplace, monkeypatch, session_factory
):
    clock = [START]
    monkeypatch.setattr(attendance, "utc_now", lambda: clock[0])
    with session_factory.begin() as session:
        org = workplace.organization_id
        chairs = [
            create_location(
                session,
                organization_id=org,
                branch_id=branch_id,
                kind="chair",
                name=f"Учебное кресло {i}",
            ).id
            for i, branch_id in enumerate(
                (workplace.first, workplace.first, workplace.second), 1
            )
        ]
        set_chair_preference(
            session,
            organization_id=org,
            branch_id=workplace.first,
            employee_id=workplace.employee_id,
            location_id=chairs[0],
        )
    login(client, workplace)
    first = client.post(f"{API}/check-in", json=checkin_request(workplace.first)).json()
    assert first["preferred_chair_id"] == str(chairs[0]) and first["chair_id"] is None
    path = f"{API}/{first['id']}"
    assert (
        client.put(f"{path}/chair", json={"chair_id": str(chairs[2])}).status_code
        == 404
    )
    selected = client.put(f"{path}/chair", json={"chair_id": str(chairs[1])}).json()
    assert selected["chair_id"] == str(chairs[1])
    clock[0] += timedelta(minutes=2)
    badge = client.post(f"{path}/badge").json()
    assert timestamp(badge["badge_confirmed_at"]) == clock[0]
    assert not badge["badge_reminder"] and badge["corrections"] == []
    clock[0] += timedelta(minutes=3)
    assert (
        client.post(f"{path}/badge").json()["badge_confirmed_at"]
        == badge["badge_confirmed_at"]
    )
    assert client.post(f"{path}/finish").status_code == 200

    second = client.post(
        f"{API}/check-in", json=checkin_request(workplace.second)
    ).json()
    assert second["id"] != first["id"] and second["preferred_chair_id"] is None
    login(client, workplace, Role.ADMIN)
    assert client.get(path).status_code == 200
    assert client.get(f"{API}/{second['id']}").status_code == 404
    login(client, workplace, Role.OWNER)
    assert client.get(f"{API}/{second['id']}").status_code == 200


def test_concurrent_checkin_requests_share_one_workday(app, workplace, session_factory):
    def arrive(_):
        with TestClient(app, headers=MUTATION) as client:
            login(client, workplace)
            response = client.post(
                f"{API}/check-in", json=checkin_request(workplace.first)
            )
            assert response.status_code == 200
            return response.json()["id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert len(set(pool.map(arrive, range(2)))) == 1
    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Workday)) == 1
        assert (
            session.scalar(select(func.count()).select_from(WorkdayCheckinRequest)) == 2
        )


def test_dikidi_schedule_resync_keeps_confirmed_workday(
    client, workplace, monkeypatch, session_factory
):
    clock = [START + timedelta(minutes=5)]
    monkeypatch.setattr(attendance, "utc_now", lambda: clock[0])
    branch_scope = {
        "organization_id": workplace.organization_id,
        "branch_id": workplace.first,
    }
    project = "901"
    worker = "synthetic-employee"
    day = START.date()

    def observe(session, row, observed_at):
        apply_observation(
            session,
            **branch_scope,
            observation=Observation(
                project,
                day,
                day,
                captured_at=observed_at,
                schedule=Section("complete", (row,)),
            ),
        )

    with session_factory.begin() as session:
        bind_employee(
            session,
            **branch_scope,
            project_id=project,
            employee_external_id=worker,
            employee_id=workplace.employee_id,
        )
        observe(
            session,
            ScheduleDay(worker, day, (Interval(START, START + timedelta(hours=4)),)),
            clock[0],
        )
    login(client, workplace)
    arrival = client.post(
        f"{API}/check-in", json=checkin_request(workplace.first)
    ).json()
    assert timestamp(arrival["planned_starts_at"]) == START
    plan_id = UUID(arrival["work_shift_id"])
    clock[0] += timedelta(hours=2)
    detail = f"{API}/{arrival['id']}"
    ended = client.post(f"{detail}/finish").json()

    shifted = START + timedelta(hours=1)
    with session_factory.begin() as session:
        observe(
            session,
            ScheduleDay(
                worker, day, (Interval(shifted, shifted + timedelta(hours=4)),)
            ),
            clock[0] + timedelta(minutes=1),
        )
        assert session.get_one(WorkShift, plan_id).starts_at == shifted
    with session_factory.begin() as session:
        observe(
            session,
            ScheduleDay(worker, day, day_off=True),
            clock[0] + timedelta(minutes=2),
        )
        assert session.get_one(WorkShift, plan_id).cancelled_at is not None
    after = client.get(detail).json()
    for key in (
        "work_shift_id",
        "planned_starts_at",
        "planned_ends_at",
        "checked_in_at",
        "ended_at",
        "violations",
    ):
        assert after[key] == ended[key]


def test_finish_survives_queue_failure_and_does_not_repeat_the_request(
    client, workplace, monkeypatch, session_factory
):
    calls = []

    def failed_refresh(session, day):
        calls.append(day.id)
        assert day.ended_at is not None
        raise SQLAlchemyError("synthetic queue failure")

    monkeypatch.setattr(workday_api, "request_report_refresh", failed_refresh)
    login(client, workplace)
    first = client.post(f"{API}/check-in", json=checkin_request(workplace.first)).json()
    path = f"{API}/{first['id']}"
    result = client.post(f"{path}/finish")
    assert result.status_code == 200
    ended = result.json()
    assert (
        ended["status"] == "ended" and ended["report_refresh"]["state"] == "unavailable"
    )
    with session_factory() as session:
        assert session.get_one(Workday, UUID(first["id"])).ended_at == timestamp(
            ended["ended_at"]
        )
    repeat = client.post(f"{path}/finish").json()
    assert repeat["ended_at"] == ended["ended_at"] and repeat["report_refresh"] is None
    assert calls == [UUID(first["id"])]


def test_upgrade_from_populated_0009_preserves_planned_shift(
    bare_postgres_url, monkeypatch
):
    monkeypatch.setenv("BARBEROPT_DATABASE_URL", bare_postgres_url)
    config = Config(ALEMBIC_INI)
    command.upgrade(config, "0009_camouflage_procedures")
    engine = create_database_engine(bare_postgres_url)
    try:
        with Session(engine) as session, session.begin():
            org = bootstrap_demo(session, token_urlsafe(27))
            branch = session.scalar(
                select(Branch.id).where(Branch.organization_id == org.id)
            )
            employee = session.scalar(
                select(Employee.id).where(Employee.organization_id == org.id)
            )
            shift = plan(
                session,
                Workplace(org.id, employee, branch, branch, ""),
                branch,
                START,
                START + timedelta(hours=1),
            )
        command.upgrade(config, "head")
        command.check(config)
        with Session(engine) as session:
            assert session.get_one(WorkShift, shift).starts_at == START
            assert session.scalar(select(func.count()).select_from(Workday)) == 0
    finally:
        engine.dispose()
