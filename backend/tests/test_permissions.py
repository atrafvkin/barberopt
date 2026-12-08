from dataclasses import dataclass, field
from datetime import datetime
from secrets import token_urlsafe
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from barberopt.auth.models import Account, AccountEvent, AuthSession, Role
from barberopt.auth.security import password_hasher
from barberopt.bootstrap import DEMO_ACCOUNTS, bootstrap_demo
from barberopt.config import Settings
from barberopt.main import create_app
from barberopt.models import Branch, Employee, EmployeeBranch, Organization, WorkShift

MUTATION = {"X-Barberopt-Request": "1"}


@dataclass(frozen=True)
class Scenario:
    password: str = field(repr=False)
    other_employee: UUID
    masked_branch: UUID
    foreign_branch: UUID
    foreign_account: UUID


@pytest.fixture
def scenario(session_factory: sessionmaker[Session]) -> Scenario:
    password = token_urlsafe(18)
    with session_factory.begin() as db:
        demo = bootstrap_demo(db, password)
        branch_a, branch_b = db.scalars(
            select(Branch)
            .where(Branch.organization_id == demo.id)
            .order_by(Branch.code)
        ).all()
        master = db.scalars(
            select(Account).where(
                Account.organization_id == demo.id, Account.role == Role.MASTER
            )
        ).one()
        foreign = Organization(slug="second-synthetic-org", name="Вторая демо")
        db.add(foreign)
        db.flush()
        different_master = Employee(organization_id=demo.id, name="Другой сотрудник")
        foreign_employee = Employee(
            organization_id=foreign.id, name="Внешний сотрудник"
        )
        foreign_branch = Branch(
            organization_id=foreign.id, code="second-1", name="Внешний филиал"
        )
        db.add_all([different_master, foreign_employee, foreign_branch])
        db.flush()
        foreign_account = Account(
            organization_id=foreign.id,
            email="another@barberopt.test",
            role=Role.MASTER,
            employee_id=foreign_employee.id,
            password_hash=password_hasher.hash(password),
        )
        db.add(foreign_account)
        db.add_all(
            [
                EmployeeBranch(
                    organization_id=demo.id,
                    employee_id=different_master.id,
                    branch_id=branch_b.id,
                ),
                EmployeeBranch(
                    organization_id=foreign.id,
                    employee_id=foreign_employee.id,
                    branch_id=foreign_branch.id,
                ),
            ]
        )
        db.flush()
        timezone = ZoneInfo("Europe/Moscow")
        for org_id, employee_id, branch_id in [
            (demo.id, master.employee_id, branch_a.id),
            (demo.id, master.employee_id, branch_b.id),
            (demo.id, different_master.id, branch_b.id),
            (foreign.id, foreign_employee.id, foreign_branch.id),
        ]:
            db.add(
                WorkShift(
                    organization_id=org_id,
                    employee_id=employee_id,
                    branch_id=branch_id,
                    starts_at=datetime(2030, 1, 1, 9, tzinfo=timezone),
                    ends_at=datetime(2030, 1, 1, 18, tzinfo=timezone),
                )
            )
        return Scenario(
            password,
            different_master.id,
            branch_b.id,
            foreign_branch.id,
            foreign_account.id,
        )


def login(client: TestClient, email: str, password: str) -> dict:
    response = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
        headers=MUTATION,
    )
    assert response.status_code == 200
    view = response.json()
    assert set(view) == {"id", "email", "role", "employee_id", "organization_id"}
    assert "httponly" in response.headers["Set-Cookie"].lower()
    assert "samesite=strict" in response.headers["Set-Cookie"].lower()
    return view


def test_role_policies_are_enforced_by_backend(
    postgres_url: str, scenario: Scenario
) -> None:
    settings = Settings(database_url=postgres_url, environment="local")
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/v1/shifts").status_code == 401
        owner = login(client, DEMO_ACCOUNTS[Role.OWNER].upper(), scenario.password)
        assert owner["role"] == "owner"
        assert client.get("/api/v1/organization").json()["timezone"] == "Europe/Moscow"
        assert len(client.get("/api/v1/shifts").json()) == 3
        assert (
            client.get(
                "/api/v1/shifts", params={"branch_id": str(scenario.foreign_branch)}
            ).json()
            == []
        )

        admin = login(client, DEMO_ACCOUNTS[Role.ADMIN], scenario.password)
        assert admin["role"] == "admin"
        assert [branch["code"] for branch in client.get("/api/v1/branches").json()] == [
            "demo-1"
        ]
        assert len(client.get("/api/v1/shifts").json()) == 1
        assert (
            client.get(
                "/api/v1/shifts", params={"branch_id": str(scenario.masked_branch)}
            ).json()
            == []
        )
        assert (
            client.post(
                f"/api/v1/accounts/{owner['id']}/disable", headers=MUTATION
            ).status_code
            == 403
        )

        master = login(client, DEMO_ACCOUNTS[Role.MASTER], scenario.password)
        assert master["role"] == "master"
        assert len(client.get("/api/v1/branches").json()) == 2
        shifts = client.get("/api/v1/shifts").json()
        assert len(shifts) == 2
        assert {shift["employee_id"] for shift in shifts} == {master["employee_id"]}
        assert {shift["starts_at"] for shift in shifts} == {"2030-01-01T06:00:00Z"}
        assert (
            client.post(
                f"/api/v1/accounts/{owner['id']}/disable", headers=MUTATION
            ).status_code
            == 403
        )


def test_owner_account_lifecycle_and_revocation(
    postgres_url: str, scenario: Scenario, session_factory: sessionmaker[Session]
) -> None:
    settings = Settings(database_url=postgres_url, environment="local")
    app = create_app(settings)
    account_password = token_urlsafe(18)
    payload = {
        "email": "new-demo-master@barberopt.test",
        "password": account_password,
        "role": "master",
        "employee_id": str(scenario.other_employee),
    }
    with TestClient(app) as owner, TestClient(app) as new_master:
        login(owner, DEMO_ACCOUNTS[Role.OWNER], scenario.password)
        foreign = owner.post(
            f"/api/v1/accounts/{scenario.foreign_account}/disable", headers=MUTATION
        )
        assert foreign.status_code == 404
        foreign_grant = owner.post(
            "/api/v1/accounts",
            headers=MUTATION,
            json={
                "email": "new-demo-admin@barberopt.test",
                "password": account_password,
                "role": "admin",
                "branch_ids": [str(scenario.foreign_branch)],
            },
        )
        assert foreign_grant.status_code == 422
        created = owner.post("/api/v1/accounts", headers=MUTATION, json=payload)
        assert created.status_code == 201
        created_id = UUID(created.json()["id"])
        assert (
            owner.post("/api/v1/accounts", headers=MUTATION, json=payload).status_code
            == 409
        )

        login(new_master, payload["email"], account_password)
        assert new_master.get("/api/v1/auth/me").status_code == 200
        assert (
            owner.post(
                f"/api/v1/accounts/{created_id}/disable", headers=MUTATION
            ).status_code
            == 204
        )
        assert (
            owner.post(
                f"/api/v1/accounts/{created_id}/disable", headers=MUTATION
            ).status_code
            == 204
        )
        assert new_master.get("/api/v1/auth/me").status_code == 401
        limit = new_master.post(
            "/api/v1/auth/login",
            headers=MUTATION,
            json={"email": payload["email"], "password": account_password},
        )
        assert limit.status_code == 401

    with session_factory() as db:
        actions = db.scalars(
            select(AccountEvent.action)
            .where(AccountEvent.target_id == created_id)
            .order_by(AccountEvent.created_at)
        ).all()
        assert actions == ["created", "disabled"]
        assert (
            db.scalars(
                select(AuthSession).where(AuthSession.account_id == created_id)
            ).first()
            is None
        )


def test_cookie_attributes_csrf_and_logout(
    postgres_url: str, scenario: Scenario
) -> None:
    settings = Settings(database_url=postgres_url, environment="production")
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        credentials = {
            "email": DEMO_ACCOUNTS[Role.MASTER],
            "password": scenario.password,
        }
        assert client.post("/api/v1/auth/login", json=credentials).status_code == 403
        assert (
            client.post(
                "/api/v1/auth/login",
                json=credentials,
                headers={**MUTATION, "Sec-Fetch-Site": "cross-site"},
            ).status_code
            == 403
        )
        good = client.post("/api/v1/auth/login", json=credentials, headers=MUTATION)
        assert good.status_code == 200
        assert ["secure", "httponly", "samesite=strict"] == [
            name
            for name in ("secure", "httponly", "samesite=strict")
            if name in good.headers["Set-Cookie"].lower()
        ]
        assert client.get("/api/v1/auth/me").status_code == 200
        assert client.post("/api/v1/auth/logout").status_code == 403
        assert client.post("/api/v1/auth/logout", headers=MUTATION).status_code == 204
        assert client.get("/api/v1/auth/me").status_code == 401


def test_expired_session_invalid_and_validation_redacts_sensitive_values(
    postgres_url: str, scenario: Scenario, session_factory: sessionmaker[Session]
) -> None:
    invalid_value = token_urlsafe(18)
    settings = Settings(database_url=postgres_url, environment="local")
    with TestClient(create_app(settings)) as client:
        invalid = client.post(
            "/api/v1/auth/login",
            json={"email": "wrong", "password": invalid_value},
            headers=MUTATION,
        )
        assert invalid.status_code == 422
        assert invalid_value not in invalid.text
        login(client, DEMO_ACCOUNTS[Role.MASTER], scenario.password)
        with session_factory.begin() as db:
            session = db.scalars(select(AuthSession)).one()
            session.expires_at = datetime(2000, 1, 1, tzinfo=ZoneInfo("UTC"))
        assert client.get("/api/v1/auth/me").status_code == 401
