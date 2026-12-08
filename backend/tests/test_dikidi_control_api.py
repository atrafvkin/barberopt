from dataclasses import dataclass, field
from datetime import UTC, datetime
from io import BytesIO
from secrets import token_urlsafe
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from barberopt.auth.models import Role
from barberopt.bootstrap import DEMO_ACCOUNTS, bootstrap_demo
from barberopt.config import Settings
from barberopt.integrations.dikidi_control.api import UPLOAD_LIMIT
from barberopt.integrations.dikidi_control.models import DikidiConnection
from barberopt.integrations.dikidi_control.queue import MOSCOW
from barberopt.integrations.dikidi_data.contracts import Observation, Section
from barberopt.integrations.dikidi_data.sync import apply_observation
from barberopt.main import create_app
from barberopt.organizations.models import Branch, Organization

MUTATION = {"X-Barberopt-Request": "1"}
UPLOAD = {**MUTATION, "Content-Type": "application/octet-stream"}
BASE = "/api/v1/integrations/dikidi/connections"


@dataclass(frozen=True)
class Scenario:
    password: str = field(repr=False)
    first: UUID
    masked: UUID
    foreign: UUID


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
            session.add(connection)
            connections.append(connection)
        session.flush()
        return Scenario(password, *(connection.id for connection in connections))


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
                visits=Section(state="complete"),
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
        assert connection["schedule"]["state"] == "absent"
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
    postgres_url: str, operator_scenario: Scenario, caplog: pytest.LogCaptureFixture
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
        assert marker not in invalid.text + uploaded.text + caplog.text
        assert phone not in uploaded.text + caplog.text
