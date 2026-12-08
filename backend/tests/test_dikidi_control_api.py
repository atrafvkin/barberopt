import json
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from io import BytesIO
from secrets import token_urlsafe
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from barberopt.auth.models import Role
from barberopt.bootstrap import DEMO_ACCOUNTS, bootstrap_demo
from barberopt.config import Settings
from barberopt.integrations.dikidi_control.api import UPLOAD_LIMIT
from barberopt.integrations.dikidi_control.models import DikidiConnection
from barberopt.integrations.dikidi_control.queue import (
    MOSCOW,
    Mode,
    Period,
    enqueue,
    lock_connection,
)
from barberopt.integrations.dikidi_control.worker import CollectionFailure, run_one
from barberopt.integrations.dikidi_data.catalog import load_rules
from barberopt.integrations.dikidi_data.contracts import (
    DayEvidence,
    Observation,
    Section,
    ServiceLine,
    VisitObservation,
)
from barberopt.integrations.dikidi_data.models import DikidiReview
from barberopt.integrations.dikidi_data.sync import (
    apply_observation,
    bind_employee,
    excel_employee_bindings,
    scoped_source,
)
from barberopt.integrations.models import ExternalIdentity, ImportRun
from barberopt.main import create_app
from barberopt.organizations.models import Branch, Organization
from barberopt.staff.models import Employee, EmployeeBranch

MUTATION = {"X-Barberopt-Request": "1"}
UPLOAD = {**MUTATION, "Content-Type": "application/octet-stream"}
BASE = "/api/v1/integrations/dikidi/connections"


@dataclass(frozen=True)
class Scenario:
    password: str = field(repr=False)
    first: UUID
    masked: UUID
    foreign: UUID
    first_employee: UUID
    masked_employee: UUID
    foreign_employee: UUID


@pytest.fixture
def operator_scenario(session_factory: sessionmaker[Session]) -> Scenario:
    password = token_urlsafe(18)
    with session_factory.begin() as session:
        org = bootstrap_demo(session, password)
        first, masked = session.scalars(
            select(Branch).where(Branch.organization_id == org.id).order_by(Branch.code)
        ).all()
        foreign = Organization(slug="other-test", name="иная учебная организация")
        session.add(foreign)
        session.flush()
        other_branch = Branch(
            organization_id=foreign.id, code="other", name="иной учебный филиал"
        )
        session.add(other_branch)
        session.flush()
        connections = []
        employees = []
        for project, branch in (
            ("1001", first),
            ("1002", masked),
            ("1003", other_branch),
        ):
            connection = DikidiConnection(
                organization_id=branch.organization_id,
                branch_id=branch.id,
                project_id=project,
            )
            employee = Employee(
                organization_id=branch.organization_id,
                name="учебный сотрудник",
            )
            session.add_all((connection, employee))
            connections.append(connection)
            employees.append(employee)
        session.flush()
        for connection, employee in zip(connections, employees, strict=True):
            session.add(
                EmployeeBranch(
                    organization_id=connection.organization_id,
                    branch_id=connection.branch_id,
                    employee_id=employee.id,
                )
            )
        return Scenario(
            password,
            *(connection.id for connection in connections),
            *(employee.id for employee in employees),
        )


def authenticate(client: TestClient, role: Role, scenario: Scenario) -> None:
    result = client.post(
        "/api/v1/auth/login",
        json={"email": DEMO_ACCOUNTS[role], "password": scenario.password},
        headers=MUTATION,
    )
    assert result.status_code == 200


def test_browser_control_enforces_server_role_branch_and_csrf(
    postgres_url: str, operator_scenario: Scenario
) -> None:
    scenario = operator_scenario
    with TestClient(
        create_app(Settings(database_url=postgres_url, environment="local"))
    ) as client:
        assert client.get(BASE).status_code == 401
        authenticate(client, Role.OWNER, scenario)
        owner = client.get(BASE)
        assert owner.status_code == 200
        assert owner.headers["cache-control"] == "no-store"
        assert {x["id"] for x in owner.json()["connections"]} == {
            str(scenario.first),
            str(scenario.masked),
        }
        assert "project_id" not in owner.text
        assert (
            client.post(
                f"{BASE}/{scenario.foreign}/sync",
                headers=MUTATION,
                json={"mode": "morning"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"{BASE}/{scenario.first}/sync", json={"mode": "morning"}
            ).status_code
            == 403
        )
        created = client.post(
            f"{BASE}/{scenario.first}/sync", headers=MUTATION, json={"mode": "morning"}
        )
        assert created.status_code == 200 and created.json()["state"] == "queued"
        job_id = created.json()["job"]["id"]

        authenticate(client, Role.ADMIN, scenario)
        assert [x["id"] for x in client.get(BASE).json()["connections"]] == [
            str(scenario.first)
        ]
        assert (
            client.post(
                f"{BASE}/{scenario.masked}/sync",
                headers=MUTATION,
                json={"mode": "morning"},
            ).status_code
            == 404
        )
        invalid = client.post(
            f"{BASE}/{scenario.masked}/excel",
            params={
                "format": "xlsx",
                "start_date": "2030-01-15",
                "end_date": "2030-01-15",
            },
            headers=UPLOAD,
            content=b"synthetic upload",
        )
        assert invalid.status_code == 404
        coalesced = client.post(
            f"{BASE}/{scenario.first}/sync", headers=MUTATION, json={"mode": "morning"}
        )
        assert coalesced.json()["state"] == "coalesced"
        assert coalesced.json()["job"]["id"] == job_id

        authenticate(client, Role.MASTER, scenario)
        assert client.get(BASE).status_code == 403
        assert (
            client.post(
                f"{BASE}/{scenario.first}/sync",
                headers=MUTATION,
                json={"mode": "morning"},
            ).status_code
            == 403
        )


def test_freshness_uses_complete_coverage_and_on_demand_coalesces(
    postgres_url: str,
    session_factory: sessionmaker[Session],
    operator_scenario: Scenario,
) -> None:
    at = datetime.now(UTC)
    day = at.astimezone(MOSCOW).date()
    with session_factory.begin() as session:
        connection = session.get_one(DikidiConnection, operator_scenario.first)
        result = apply_observation(
            session,
            organization_id=connection.organization_id,
            branch_id=connection.branch_id,
            observation=Observation(
                project_id=connection.project_id,
                start_date=day,
                end_date=day,
                captured_at=at,
                visits=Section(
                    state="complete",
                    evidence=(
                        DayEvidence(
                            day,
                            scope_confirmed=True,
                            list_complete=True,
                            listed_count=0,
                        ),
                    ),
                ),
            ),
        )
        assert result.status == "empty"

    with TestClient(
        create_app(Settings(database_url=postgres_url, environment="local"))
    ) as client:
        authenticate(client, Role.ADMIN, operator_scenario)
        (connection,) = client.get(
            BASE, params={"start_date": day.isoformat(), "end_date": day.isoformat()}
        ).json()["connections"]
        assert connection["visits"]["fresh"] is True
        assert connection["visits"]["state"] == "empty"
        assert connection["visits"]["fields"]["statuses"]["fresh"] is True
        assert (
            connection["visits"]["fields"]["cancellations"]["availability"] == "partial"
        )
        assert connection["schedule"]["state"] == "absent"
        assert connection["services"]["availability"] == "unavailable"
        response = client.post(
            f"{BASE}/{operator_scenario.first}/sync",
            headers=MUTATION,
            json={
                "mode": "evening",
                "start_date": day.isoformat(),
                "end_date": day.isoformat(),
                "only_if_stale": True,
            },
        )
        assert response.status_code == 200
        assert response.json() == {"state": "fresh", "job": None}


def test_excel_raw_bound_errors_and_safe_partial_import(
    postgres_url: str,
    session_factory: sessionmaker[Session],
    operator_scenario: Scenario,
    caplog: pytest.LogCaptureFixture,
) -> None:
    marker = token_urlsafe(24)
    phone = "+7" + "0" * 10
    book = Workbook()
    sheet = book.active
    sheet.title = "08.12.2026"
    sheet["B1"] = "учебный мастер"
    sheet["A2"] = "10:00"
    sheet["A3"] = "10:05"
    sheet["B2"] = f"10:00 - 10:30    (800 RUB)\n{marker}\n{phone}\n1) Стрижка Барбер"
    buffer = BytesIO()
    book.save(buffer)
    book.close()
    url = f"{BASE}/{operator_scenario.first}/excel"
    params = {"format": "xlsx", "start_date": "2026-12-08", "end_date": "2026-12-08"}

    def import_counts():
        with session_factory() as session:
            return tuple(
                session.scalar(select(func.count()).select_from(model))
                for model in (ImportRun, DikidiReview)
            )

    before = import_counts()
    with TestClient(
        create_app(Settings(database_url=postgres_url, environment="local"))
    ) as client:
        authenticate(client, Role.ADMIN, operator_scenario)
        assert (
            client.post(
                url, params=params, headers=MUTATION, content=b"synthetic"
            ).status_code
            == 415
        )
        assert (
            client.post(
                url,
                params=params,
                headers={**UPLOAD, "Content-Length": str(UPLOAD_LIMIT + 1)},
                content=b"oversized",
            ).status_code
            == 413
        )
        assert (
            client.post(url, params=params, headers=UPLOAD, content=b"").status_code
            == 422
        )
        invalid = client.post(
            url, params=params, headers=UPLOAD, content=marker.encode()
        )
        assert invalid.status_code == 422
        preview_url = f"{url}/preview"
        assert (
            client.post(
                preview_url, params=params, content=buffer.getvalue()
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"{BASE}/{operator_scenario.masked}/excel/preview",
                params=params,
                headers=UPLOAD,
                content=buffer.getvalue(),
            ).status_code
            == 404
        )
        preview = client.post(
            preview_url, params=params, headers=UPLOAD, content=buffer.getvalue()
        )
        assert preview.status_code == 200
        assert preview.headers["cache-control"] == "no-store"
        assert preview.json()["candidates"] == 1
        assert preview.json()["held"] == 1
        assert preview.json()["would_create"] == 0
        assert preview.json()["items"][0]["decision"] == "held"
        assert import_counts() == before
        uploaded = client.post(
            url, params=params, headers=UPLOAD, content=buffer.getvalue()
        )
        assert uploaded.status_code == 200
        result = uploaded.json()
        assert result["status"] == "partial"
        assert result["counts"]["held"] == 1
        assert set(result) == {
            "status",
            "error_code",
            "run_id",
            "counts",
            "section_quality",
        }
        assert marker not in invalid.text + preview.text + uploaded.text + caplog.text
        assert phone not in preview.text + uploaded.text + caplog.text
        overview = client.get(
            BASE,
            params={"start_date": params["start_date"], "end_date": params["end_date"]},
        )
        assert overview.json()["connections"][0]["review_count"] == 1


def test_metrics_respect_role_branch_and_employee_membership(
    postgres_url: str, operator_scenario: Scenario
) -> None:
    scenario = operator_scenario
    with TestClient(
        create_app(Settings(database_url=postgres_url, environment="local"))
    ) as client:

        def metrics(connection: UUID, employee: UUID):
            return client.get(
                f"{BASE}/{connection}/metrics",
                params={"day": "2026-01-15", "employee_id": str(employee)},
            )

        assert metrics(scenario.first, scenario.first_employee).status_code == 401
        authenticate(client, Role.OWNER, scenario)
        assert metrics(scenario.first, scenario.first_employee).status_code == 200
        assert metrics(scenario.masked, scenario.masked_employee).status_code == 200
        assert metrics(scenario.foreign, scenario.foreign_employee).status_code == 404
        assert metrics(scenario.first, scenario.masked_employee).status_code == 404
        assert metrics(scenario.first, scenario.foreign_employee).status_code == 404

        authenticate(client, Role.ADMIN, scenario)
        assert metrics(scenario.first, scenario.first_employee).status_code == 200
        assert metrics(scenario.masked, scenario.masked_employee).status_code == 404
        assert metrics(scenario.first, scenario.masked_employee).status_code == 404

        authenticate(client, Role.MASTER, scenario)
        assert metrics(scenario.first, scenario.first_employee).status_code == 403


def test_metrics_return_totals_with_day_specific_journal_coverage(
    postgres_url: str,
    session_factory: sessionmaker[Session],
    operator_scenario: Scenario,
) -> None:
    scenario = operator_scenario
    day = date(2026, 1, 15)
    empty_day = day + timedelta(days=1)
    partial_day = day + timedelta(days=2)
    absent_day = day + timedelta(days=3)
    with session_factory.begin() as session:
        connection = session.get_one(DikidiConnection, scenario.first)
        scope = {
            "organization_id": connection.organization_id,
            "branch_id": connection.branch_id,
        }
        bind_employee(
            session,
            **scope,
            project_id=connection.project_id,
            employee_external_id="demo-employee",
            employee_id=scenario.first_employee,
        )
        visits = (
            VisitObservation(
                "demo-completed",
                "demo-employee",
                datetime.combine(day, time(10), MOSCOW),
                status="completed",
                status_observed=True,
                services_complete=True,
                services_fulfilled=True,
                services=(
                    ServiceLine("Стрижка Барбер", quantity=1),
                    ServiceLine("Камуфляж головы", quantity=1),
                    ServiceLine("Камуфляж бороды", quantity=1),
                ),
                amount_minor=120_000,
            ),
            VisitObservation(
                "demo-planned",
                "demo-employee",
                datetime.combine(day, time(11), MOSCOW),
                status="planned",
                status_observed=True,
                services_complete=True,
                services=(ServiceLine("Камуфляж головы"),),
                amount_minor=60_000,
            ),
            VisitObservation(
                "demo-no-show",
                "demo-employee",
                datetime.combine(day, time(12), MOSCOW),
                status="no_show",
                status_observed=True,
                services_complete=True,
                services=(ServiceLine("Камуфляж бороды"),),
                amount_minor=30_000,
            ),
            VisitObservation(
                "demo-cancelled",
                "demo-employee",
                datetime.combine(day, time(13), MOSCOW),
                status="cancelled",
                status_observed=True,
                services_complete=True,
            ),
        )
        proof = DayEvidence(
            day,
            scope_confirmed=True,
            list_complete=True,
            details_complete=True,
            statuses_complete=True,
            cancellations_covered=True,
            listed_count=len(visits),
        )
        empty_proof = DayEvidence(
            empty_day,
            scope_confirmed=True,
            list_complete=True,
            cancellations_covered=True,
            listed_count=0,
        )
        for observed_day, section, expected_status in (
            (day, Section("complete", visits, (proof,)), "success"),
            (empty_day, Section("complete", evidence=(empty_proof,)), "empty"),
            (partial_day, Section("partial"), "partial"),
        ):
            result = apply_observation(
                session,
                **scope,
                observation=Observation(
                    project_id=connection.project_id,
                    start_date=observed_day,
                    end_date=observed_day,
                    visits=section,
                ),
            )
            assert result.status == expected_status

    with TestClient(
        create_app(Settings(database_url=postgres_url, environment="local"))
    ) as client:
        authenticate(client, Role.ADMIN, scenario)

        def metrics(observed_day: date) -> dict:
            response = client.get(
                f"{BASE}/{scenario.first}/metrics",
                params={
                    "day": observed_day.isoformat(),
                    "employee_id": str(scenario.first_employee),
                },
            )
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            return response.json()

        complete = metrics(day)
        assert set(complete) == {"metrics", "journal"}
        expected = {
            "employee_id": str(scenario.first_employee),
            "day": day.isoformat(),
            "visits": 4,
            "completed_visits": 1,
            "completed_services": 3,
            "head_camouflages": 1,
            "beard_camouflages": 1,
            "planned": 1,
            "no_shows": 1,
            "cancellations": 1,
            "unknown_statuses": 0,
            "quoted_cost_minor": 210_000,
            "priced_visits": 3,
        }
        assert {k: complete["metrics"][k] for k in expected} == expected
        assert complete["metrics"]["measures"]["arrived"]["value"] == 1
        assert complete["metrics"]["measures"]["head_camouflages"]["known_minimum"] == 1
        assert complete["journal"]["state"] == "complete"
        assert complete["journal"]["covered_days"] == 1

        for observed_day, state in (
            (empty_day, "empty"),
            (partial_day, "partial"),
            (absent_day, "absent"),
        ):
            result = metrics(observed_day)
            assert result["metrics"]["visits"] == 0
            assert result["metrics"]["quoted_cost_minor"] is None
            assert result["metrics"]["measures"]["visits"]["value"] == (
                0 if state == "empty" else None
            )
            assert result["journal"]["state"] == state
            assert result["journal"]["requested_days"] == 1
            assert result["journal"]["covered_days"] == int(state == "empty")

        with session_factory.begin() as session:
            connection = session.get_one(DikidiConnection, scenario.first)
            conflict = apply_observation(
                session,
                **scope,
                observation=Observation(
                    project_id=connection.project_id,
                    start_date=day,
                    end_date=day,
                    visits=Section("complete"),
                ),
            )
            assert conflict.status == "partial"

        retained = metrics(day)
        assert {k: retained["metrics"][k] for k in expected} == expected
        assert retained["metrics"]["measures"]["visits"]["known_minimum"] == 4
        assert retained["metrics"]["measures"]["visits"]["value"] is None
        journal = retained["journal"]
        assert journal["state"] == "partial"
        assert journal["fresh"] is False
        assert journal["last_complete_at"] == complete["journal"]["last_complete_at"]
        overview = client.get(
            BASE, params={"start_date": day.isoformat(), "end_date": day.isoformat()}
        )
        assert overview.status_code == 200
        assert overview.json()["connections"][0]["visits"] == journal


def test_local_cli_confirms_cross_branch_employee_and_maps_categories(
    session_factory: sessionmaker[Session],
    operator_scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = operator_scenario
    monkeypatch.setenv("BARBEROPT_ENVIRONMENT", "local")

    def mapping(command: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "barberopt.integrations.dikidi_control",
                command,
                "--connection-id",
                str(scenario.masked),
                *args,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    external_id = "confirmed-other-branch-id"
    excel_header = "Учебный заголовок"
    for _ in range(2):
        bound = mapping(
            "bind-employee",
            "--external-employee-id",
            external_id,
            "--employee-id",
            str(scenario.first_employee),
            "--excel-header",
            excel_header,
        )
        assert bound.returncode == 0
        assert json.loads(bound.stdout)["status"] == "employee_bound"
        assert external_id not in bound.stdout
        assert excel_header not in bound.stdout + bound.stderr
    conflict = mapping(
        "bind-employee",
        "--external-employee-id",
        external_id,
        "--employee-id",
        str(scenario.masked_employee),
    )
    assert conflict.returncode == 2
    assert "конфликтует с существующей привязкой" in conflict.stderr
    assert external_id not in conflict.stderr
    foreign = mapping(
        "bind-employee",
        "--external-employee-id",
        "different-organization-id",
        "--employee-id",
        str(scenario.foreign_employee),
    )
    assert foreign.returncode == 2
    assert "сотрудник не найден в организации" in foreign.stderr

    for source, value, category in (
        ("--external-id", "demo-service-id", "beard_camouflage"),
        ("--name", "Учебная услуга", "haircut"),
    ):
        result = mapping("map-service", source, value, "--category", category)
        assert result.returncode == 0
        assert json.loads(result.stdout)["status"] == "service_mapped"
        assert value not in result.stdout

    with session_factory() as session:
        connection = session.get_one(DikidiConnection, scenario.masked)
        source = scoped_source(
            session,
            connection.organization_id,
            connection.branch_id,
            connection.project_id,
        )
        assert source is not None
        identity = session.get(ExternalIdentity, (source.id, "employee", external_id))
        assert identity is not None and identity.internal_id == scenario.first_employee
        assert excel_employee_bindings(
            session,
            organization_id=connection.organization_id,
            branch_id=connection.branch_id,
            project_id=connection.project_id,
        ) == {excel_header.casefold(): external_id}
        membership = session.get(
            EmployeeBranch,
            (connection.organization_id, scenario.first_employee, connection.branch_id),
        )
        assert membership is not None
        assert (
            session.get(
                ExternalIdentity, (source.id, "employee", "different-organization-id")
            )
            is None
        )
        assert load_rules(session, source.id) == {
            "id:demo-service-id": "beard_camouflage",
            "name:учебная услуга": "haircut",
        }


def test_status_distinguishes_last_browser_attempt_and_complete_read(
    postgres_url: str,
    session_factory: sessionmaker[Session],
    operator_scenario: Scenario,
) -> None:
    at = datetime.now(UTC)
    day = at.astimezone(MOSCOW).date()
    old = at - timedelta(hours=3)

    def queue(mode, scheduled_at):
        with session_factory.begin() as session:
            connection = lock_connection(session, operator_scenario.first)
            assert connection is not None
            enqueue(
                session, connection, mode=mode, period=Period(day, day), at=scheduled_at
            )

    queue(Mode.EVENING, old)

    def collect(claim):
        return Observation(
            project_id=claim.project_id,
            start_date=day,
            end_date=day,
            captured_at=old,
            visits=Section(
                "complete",
                evidence=(
                    DayEvidence(
                        day, scope_confirmed=True, list_complete=True, listed_count=0
                    ),
                ),
            ),
        )

    assert run_one(session_factory, collect, now=lambda: old).status == "empty"
    queue(Mode.MORNING, at)

    def denied(_claim):
        raise CollectionFailure("access_denied")

    stopped = run_one(session_factory, denied, now=lambda: at)
    assert stopped.status == "auth_required"
    with TestClient(
        create_app(Settings(database_url=postgres_url, environment="local"))
    ) as client:
        authenticate(client, Role.ADMIN, operator_scenario)
        response = client.get(
            BASE, params={"start_date": day.isoformat(), "end_date": day.isoformat()}
        )
        assert response.status_code == 200
        (state,) = response.json()["connections"]
        assert datetime.fromisoformat(state["last_completed_at"]) == at
        assert datetime.fromisoformat(state["last_attempted_at"]) == at
        assert datetime.fromisoformat(state["last_success_at"]) == old
        assert datetime.fromisoformat(state["last_authorized_at"]) == old
        assert state["authorization_issue"] == "access_denied"
        assert state["visits"]["availability"] == "stale"
        assert state["visits"]["state"] == "empty"
        assert state["services"]["availability"] == "unavailable"
        assert state["excel_recommended"] is True


def test_excel_previews_scoped_header_and_gaps_without_creating_visits(
    postgres_url: str,
    session_factory: sessionmaker[Session],
    operator_scenario: Scenario,
) -> None:
    scenario = operator_scenario
    day = date(2026, 12, 8)
    next_day = day + timedelta(days=1)
    label = "Демо заголовок"
    external_id = "confirmed-synthetic-id"
    starts_at = datetime.combine(day, time(10), MOSCOW)
    with session_factory.begin() as session:
        connection = session.get_one(DikidiConnection, scenario.first)
        scope = {
            "organization_id": connection.organization_id,
            "branch_id": connection.branch_id,
        }
        bind_employee(
            session,
            **scope,
            project_id=connection.project_id,
            employee_external_id=external_id,
            employee_id=scenario.first_employee,
            excel_header=label,
        )
        apply_observation(
            session,
            **scope,
            observation=Observation(
                project_id=connection.project_id,
                start_date=day,
                end_date=day,
                visits=Section(
                    "partial",
                    (
                        VisitObservation(
                            "scoped-visit",
                            external_id,
                            starts_at,
                            ends_at=starts_at + timedelta(minutes=30),
                            services=(ServiceLine("Стрижка Барбер"),),
                            services_complete=True,
                            amount_minor=80_000,
                        ),
                    ),
                ),
            ),
        )

    book = Workbook()
    sheet = book.active
    sheet.title = "08.12.2026"
    sheet["B1"] = label
    sheet["A2"] = "10:00"
    sheet["A3"] = "10:05"
    sheet["B2"] = "10:00 - 10:30    (800 RUB)\nСинтетический клиент\n1) Стрижка Барбер"
    buffer = BytesIO()
    book.save(buffer)
    book.close()
    with TestClient(
        create_app(Settings(database_url=postgres_url, environment="local"))
    ) as client:
        authenticate(client, Role.ADMIN, scenario)
        response = client.post(
            f"{BASE}/{scenario.first}/excel/preview",
            params={
                "format": "xlsx",
                "start_date": day.isoformat(),
                "end_date": next_day.isoformat(),
            },
            headers=UPLOAD,
            content=buffer.getvalue(),
        )
        assert response.status_code == 200, response.json().get("error")
        details = response.json()
        assert details["would_create"] == 0
        assert details["matched"] == 1
        assert (details["covered_days"], details["missing_days"]) == (1, 1)
        assert label not in response.text and external_id not in response.text
