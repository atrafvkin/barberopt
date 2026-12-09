from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from barberopt.auth.models import Account, Role
from barberopt.auth.security import password_hasher
from barberopt.bootstrap import DEMO_ACCOUNTS, bootstrap_demo
from barberopt.config import Settings
from barberopt.integrations.dikidi_control.models import DikidiConnection, DikidiSyncJob
from barberopt.integrations.dikidi_data.contracts import (
    MOSCOW,
    DayEvidence,
    Observation,
    Section,
    ServiceLine,
    ServiceObservation,
    VisitObservation,
)
from barberopt.integrations.dikidi_data.sync import (
    apply_observation,
    bind_employee,
    set_service_category,
)
from barberopt.main import create_app
from barberopt.organizations.models import Branch
from barberopt.scheduling.report_models import WorkdayReportVersion
from barberopt.scheduling.workday_models import (
    Workday,
    WorkdayCorrection,
    WorkdayViolation,
)
from barberopt.staff.models import Employee, EmployeeBranch

WORKDAYS = "/api/v1/workdays"
RULES = "/api/v1/workday-report-rules"
HEADERS = {"X-Barberopt-Request": "1"}
OTHER = "report-other-master@barberopt.test"
PROJECT = "25001"
SERVICE = "synthetic-haircut"
NAME = "синтетическая стрижка"


@dataclass(frozen=True)
class Scenario:
    organization_id: UUID
    branch_id: UUID
    branch_other: UUID
    employee_id: UUID
    employee_other: UUID
    day_id: UUID
    day_other: UUID
    day_other_branch: UUID
    starts: datetime
    ends: datetime
    password: str = field(repr=False)

    @property
    def report(self):
        return f"{WORKDAYS}/{self.day_id}/report"


@pytest.fixture
def scenario(session_factory):
    password = token_urlsafe(27)
    now = datetime.now(UTC)
    with session_factory.begin() as session:
        org = bootstrap_demo(session, password)
        branch, second = session.scalars(
            select(Branch).where(Branch.organization_id == org.id).order_by(Branch.code)
        ).all()
        master = session.scalar(
            select(Account).where(
                Account.organization_id == org.id, Account.role == Role.MASTER
            )
        )
        other_employee = Employee(organization_id=org.id, name="тестовый второй мастер")
        session.add(other_employee)
        session.flush()
        other_master = Account(
            role=Role.MASTER,
            organization_id=org.id,
            employee_id=other_employee.id,
            email=OTHER,
            password_hash=password_hasher.hash(password),
        )
        session.add_all(
            (
                other_master,
                EmployeeBranch(
                    organization_id=org.id,
                    employee_id=other_employee.id,
                    branch_id=branch.id,
                ),
            )
        )
        session.flush()

        def workday(account, location):
            return Workday(
                organization_id=org.id,
                branch_id=location.id,
                employee_id=account.employee_id,
                checked_in_by_account_id=account.id,
                checked_in_at=now - timedelta(hours=2),
                ended_at=now - timedelta(minutes=10),
                timezone="Europe/Madrid",
            )

        day, day_other, day_branch = (
            workday(master, branch),
            workday(other_master, branch),
            workday(master, second),
        )
        session.add_all((day, day_other, day_branch))
        session.flush()
        return Scenario(
            org.id,
            branch.id,
            second.id,
            master.employee_id,
            other_employee.id,
            day.id,
            day_other.id,
            day_branch.id,
            day.checked_in_at,
            day.ended_at,
            password,
        )


@pytest.fixture
def app(postgres_url):
    return create_app(Settings(database_url=postgres_url, environment="local"))


def login(client, seed, role=Role.MASTER, *, email=None):
    client.headers.update(HEADERS)
    result = client.post(
        "/api/v1/auth/login",
        json={"email": email or DEMO_ACCOUNTS[role], "password": seed.password},
    )
    assert result.status_code == 200


def connect(session_factory, seed, *, enabled=True):
    with session_factory.begin() as session:
        session.add(
            DikidiConnection(
                organization_id=seed.organization_id,
                branch_id=seed.branch_id,
                project_id=PROJECT,
                enabled=enabled,
            )
        )
        for external, employee in (
            ("current-master", seed.employee_id),
            ("other-master", seed.employee_other),
        ):
            bind_employee(
                session,
                organization_id=seed.organization_id,
                branch_id=seed.branch_id,
                project_id=PROJECT,
                employee_external_id=external,
                employee_id=employee,
            )
        set_service_category(
            session,
            organization_id=seed.organization_id,
            branch_id=seed.branch_id,
            project_id=PROJECT,
            external_id=SERVICE,
            category="haircut",
        )


def observe(session_factory, seed, rows, *, captured_at=None):
    start = min(seed.starts, *(row.starts_at for row in rows)).astimezone(MOSCOW).date()
    end = max(seed.ends, *(row.starts_at for row in rows)).astimezone(MOSCOW).date()
    days = tuple(
        start + timedelta(days=index) for index in range((end - start).days + 1)
    )
    snapshot = Observation(
        PROJECT,
        start,
        end,
        captured_at=captured_at or (seed.ends + timedelta(minutes=1)),
        services=Section(
            "complete", (ServiceObservation(SERVICE, NAME, price_minor=120_000),)
        ),
        visits=Section(
            "complete",
            tuple(rows),
            tuple(
                DayEvidence(
                    day,
                    scope_confirmed=True,
                    list_complete=True,
                    details_complete=True,
                    statuses_complete=True,
                    cancellations_covered=True,
                    listed_count=sum(
                        row.starts_at.astimezone(MOSCOW).date() == day for row in rows
                    ),
                )
                for day in days
            ),
        ),
    )
    with session_factory.begin() as session:
        result = apply_observation(
            session,
            organization_id=seed.organization_id,
            branch_id=seed.branch_id,
            observation=snapshot,
        )
        assert result.status in {"success", "partial"}


def visit(
    seed,
    id,
    *,
    status="completed",
    fulfilled=True,
    amount=120_000,
    at=None,
    employee="current-master",
    complete=True,
):
    return VisitObservation(
        id,
        employee,
        at or (seed.starts + timedelta(minutes=10)),
        status=status,
        status_observed=True,
        services_complete=complete,
        services=(
            ServiceLine(
                NAME,
                SERVICE,
                price_minor=150_000,
                price_basis="line",
                quantity=1,
                fulfilled=fulfilled,
                amount_minor=amount,
            ),
        ),
    )


def preview(client, seed, edit):
    response = client.post(seed.report + "/preview", json=edit)
    assert response.status_code == 200, response.json()
    return response.json()


def command(edit, plan, *, reason=None):
    return {
        "key": str(uuid4()),
        "preview_token": plan["preview_token"],
        "edit": edit,
        "actually_confirmed": True,
        "reason": reason,
    }


def count(session_factory, table):
    with session_factory() as session:
        return session.scalar(select(func.count()).select_from(table))


def test_scoped_dikidi_default_requires_actual_performance(
    app, scenario, session_factory
):
    connect(session_factory, scenario)
    rows = (
        visit(scenario, "actual-visit"),
        visit(scenario, "arrival-only", status="arrived", fulfilled=None, amount=None),
        visit(scenario, "absent-visit", status="no_show"),
        visit(scenario, "cancelled-visit", status="cancelled"),
        visit(scenario, "before-start", at=scenario.starts - timedelta(minutes=1)),
        visit(scenario, "at-end", at=scenario.ends),
        visit(scenario, "other-employee", employee="other-master"),
    )
    observe(session_factory, scenario, rows)
    with TestClient(app) as owner:
        login(owner, scenario)
        draft = owner.get(scenario.report).json()["draft"]
        assert draft["source"]["coverage"] == "fresh", draft["source"]
        assert [row["gross_kopecks"] for row in draft["snapshot"]["services"]] == [
            120_000
        ]
        assert draft["snapshot"]["totals"]["ordinary_reward_kopecks"] is None
        assert draft["snapshot"]["totals"]["known_earnings_kopecks"] == 54_000
        assert draft["snapshot"]["totals"]["tips_kopecks"] is None
        visits = {row["external_visit_id"]: row for row in draft["source"]["visits"]}
        assert set(visits) == {
            "actual-visit",
            "arrival-only",
            "absent-visit",
            "cancelled-visit",
        }
        arrived = visits["arrival-only"]["services"][0]
        assert arrived["quoted_price_kopecks"] == 150_000
        assert arrived["performed_amount_kopecks"] is None
        assert draft["unresolved_source_line_ids"] == [arrived["id"]]

        edit = {
            "tips_kopecks": 0,
            "service_decisions": [{"line_id": arrived["id"], "action": "exclude"}],
        }
        plan = preview(owner, scenario, edit)
        assert plan["state"] == "complete"
        assert plan["snapshot"]["totals"]["earnings_kopecks"] == 54_000
        first = command(edit, plan)
        false_confirmation = owner.post(
            scenario.report + "/confirm", json={**first, "actually_confirmed": False}
        )
        assert false_confirmation.status_code == 422
        post = owner.post(scenario.report + "/confirm", json=first)
        assert post.status_code == 200, post.json()
        assert (
            post.json()["snapshot"]["totals"][
                "barbershop_share_before_expenses_kopecks"
            ]
            == 66_000
        )
        assert (
            owner.post(scenario.report + "/confirm", json=first).json() == post.json()
        )
        assert count(session_factory, WorkdayReportVersion) == 1
        assert count(session_factory, DikidiSyncJob) == 0


@pytest.mark.parametrize("action", ["match_manual", "confirm_distinct"])
def test_manual_service_late_observation_requires_explicit_match_and_frozen_rates(
    app, scenario, session_factory, action
):
    with TestClient(app) as master, TestClient(app) as owner, TestClient(app) as admin:
        login(master, scenario)
        login(owner, scenario, Role.OWNER)
        login(admin, scenario, Role.ADMIN)
        occurrence = str(uuid4())
        selection = {
            "services_complete": True,
            "manual_services": [
                {
                    "occurrence_id": occurrence,
                    "client_id": str(uuid4()),
                    "name": NAME,
                    "quantity": 1,
                    "category": "haircut",
                    "gross_kopecks": 120_000,
                }
            ],
        }
        prepared = preview(master, scenario, selection)
        assert prepared["state"] == "review_required"
        assert prepared["snapshot"]["totals"]["tips_kopecks"] is None
        assert prepared["snapshot"]["totals"]["earnings_kopecks"] is None
        original_key = command(selection, prepared)
        saved = master.post(scenario.report + "/confirm", json=original_key).json()
        assert saved["snapshot"]["services"][0]["origin"] == "manual"
        assert saved["source"]["coverage"] == "unavailable"

        connect(session_factory, scenario)
        observe(session_factory, scenario, (visit(scenario, "late-synced"),))
        assert master.get(scenario.report).json()["latest"] == saved
        revision = {"base_version": 1, "tips_kopecks": 0}
        draft = preview(master, scenario, revision)
        late_id = draft["source"]["visits"][0]["services"][0]["id"]
        assert draft["possible_service_matches"] == [
            {"source_line_id": late_id, "manual_occurrence_ids": [occurrence]}
        ]
        assert draft["snapshot"]["totals"]["known_earnings_kopecks"] == 54_000
        assert draft["snapshot"]["totals"]["earnings_kopecks"] is None

        tentative_include = {
            **revision,
            "service_decisions": [{"line_id": late_id, "action": "include"}],
        }
        refused = master.post(scenario.report + "/preview", json=tentative_include)
        assert refused.status_code == 422, refused.json()
        assert count(session_factory, WorkdayReportVersion) == 1
        assert master.get(scenario.report).json()["latest"] == saved

        rates = {"haircut_rate_bps": 5_000, "sale_rate_bps": 1_100}
        assert admin.post(RULES, json=rates).status_code == 403
        assert owner.post(RULES, json=rates).json()["version"] == 2
        if action == "match_manual":
            selected = {"line_id": late_id, "action": action, "target_id": occurrence}
            expected_earnings = 54_000
        else:
            distinct = {"line_id": late_id, "action": action}
            assert (
                master.post(
                    scenario.report + "/preview",
                    json={**revision, "service_decisions": [distinct]},
                ).status_code
                == 422
            )
            selected = {**distinct, "reason": "вторая услуга для другого клиента"}
            expected_earnings = 108_000
        revision["service_decisions"] = [selected]
        fixed = preview(master, scenario, revision)
        assert fixed["snapshot"]["rule"]["version"] == 1
        assert fixed["snapshot"]["totals"]["earnings_kopecks"] == expected_earnings
        assert fixed["state"] == "complete"
        command_without_reason = command(revision, fixed)
        assert (
            master.post(
                scenario.report + "/confirm", json=command_without_reason
            ).status_code
            == 422
        )
        result = master.post(
            scenario.report + "/confirm",
            json={
                **command_without_reason,
                "reason": "добавлено соответствие источнику",
            },
        )
        assert result.status_code == 200, result.json()
        second = result.json()
        assert second["version"] == 2
        rows = second["snapshot"]["services"]
        manual = next(row for row in rows if row["origin"] == "manual")
        assert manual["actor_account_id"] == saved["actor_account_id"]
        assert second["confirmation"]["service_decisions"][0]["action"] == action
        if action == "match_manual":
            assert len(rows) == 1 and manual["matched_line_id"] == late_id
        else:
            assert len(rows) == 2 and manual["matched_line_id"] is None
            assert (
                second["confirmation"]["service_decisions"][0]["reason"]
                == selected["reason"]
            )
        assert (
            master.post(scenario.report + "/confirm", json=original_key).json() == saved
        )
        assert (
            master.post(
                scenario.report + "/preview", json={"base_version": 2}
            ).status_code
            == 403
        )
        assert (
            admin.post(
                scenario.report + "/preview", json={"base_version": 2}
            ).status_code
            == 403
        )
        assert [
            row["version"] for row in admin.get(scenario.report + "/versions").json()
        ] == [2, 1]


def test_fresh_dikidi_does_not_duplicate_manual_service_in_first_report(
    app, scenario, session_factory
):
    with TestClient(app) as master:
        login(master, scenario)
        occurrence = str(uuid4())
        edit = {
            "services_complete": True,
            "tips_kopecks": 0,
            "manual_services": [
                {
                    "occurrence_id": occurrence,
                    "client_id": str(uuid4()),
                    "name": NAME,
                    "quantity": 1,
                    "category": "haircut",
                    "gross_kopecks": 120_000,
                }
            ],
        }
        original = preview(master, scenario, edit)
        assert original["snapshot"]["totals"]["earnings_kopecks"] == 54_000
        assert count(session_factory, WorkdayReportVersion) == 0

        connect(session_factory, scenario)
        row = visit(scenario, "late-before-first-version", amount=130_000)
        row = replace(
            row,
            services=(
                replace(row.services[0], name="синтетическая стрижка ножницами"),
            ),
        )
        observe(session_factory, scenario, (row,))
        changed = master.post(
            scenario.report + "/confirm", json=command(edit, original)
        )
        assert changed.status_code == 409
        draft = preview(master, scenario, edit)
        line = draft["source"]["visits"][0]["services"][0]
        assert line["default_selected"] and line["category"] == "haircut"
        assert line["name"] != NAME and line["performed_amount_kopecks"] == 130_000
        assert [item["occurrence_id"] for item in draft["snapshot"]["services"]] == [
            occurrence
        ]
        assert draft["possible_service_matches"] == [
            {"source_line_id": line["id"], "manual_occurrence_ids": [occurrence]}
        ]
        assert draft["state"] == "review_required"
        assert draft["snapshot"]["totals"]["known_earnings_kopecks"] == 54_000
        assert draft["snapshot"]["totals"]["earnings_kopecks"] is None

        duplicate = {
            **edit,
            "service_decisions": [{"line_id": line["id"], "action": "include"}],
        }
        assert (
            master.post(scenario.report + "/preview", json=duplicate).status_code == 422
        )
        resolved = {
            **edit,
            "service_decisions": [
                {
                    "line_id": line["id"],
                    "action": "match_manual",
                    "target_id": occurrence,
                }
            ],
        }
        decision = preview(master, scenario, resolved)
        saved = master.post(
            scenario.report + "/confirm", json=command(resolved, decision)
        )
        assert saved.status_code == 200, saved.json()
        assert saved.json()["version"] == 1
        assert saved.json()["snapshot"]["totals"]["earnings_kopecks"] == 54_000
        assert saved.json()["snapshot"]["services"][0]["matched_line_id"] == line["id"]


def test_stale_source_update_and_unknown_actual_amount(app, scenario, session_factory):
    connect(session_factory, scenario)
    observed = visit(scenario, "unknown-amount", amount=None)
    observe(session_factory, scenario, (observed,))
    with TestClient(app) as client:
        login(client, scenario)
        edit = {"tips_kopecks": 0}
        stale = preview(client, scenario, edit)
        assert stale["snapshot"]["totals"]["services_kopecks"] is None
        assert stale["snapshot"]["totals"]["earnings_kopecks"] is None
        assert stale["snapshot"]["services"][0]["gross_kopecks"] is None

        observe(
            session_factory,
            scenario,
            (visit(scenario, "unknown-amount", amount=120_000),),
            captured_at=scenario.ends + timedelta(minutes=2),
        )
        cancelled = client.post(scenario.report + "/confirm", json=command(edit, stale))
        assert cancelled.status_code == 409, cancelled.json()
        assert cancelled.json()["error"]["code"] == "workday_report_stale_preview"
        assert count(session_factory, WorkdayReportVersion) == 0
        assert (
            preview(client, scenario, edit)["snapshot"]["totals"]["earnings_kopecks"]
            == 54_000
        )


def test_refresh_is_explicit_scoped_and_coalesced(app, scenario, session_factory):
    connect(session_factory, scenario)
    with TestClient(app) as master, TestClient(app) as other, TestClient(app) as admin:
        login(master, scenario)
        login(other, scenario, email=OTHER)
        login(admin, scenario, Role.ADMIN)
        for _ in range(2):
            assert master.get(scenario.report).status_code == 200
        assert count(session_factory, DikidiSyncJob) == 0
        assert other.post(scenario.report + "/refresh").status_code == 404
        first = master.post(scenario.report + "/refresh").json()
        second = master.post(scenario.report + "/refresh").json()
        assert first["state"] == "queued" and second["state"] == "coalesced"
        assert first["job_id"] == second["job_id"]
        assert count(session_factory, DikidiSyncJob) == 1
        assert (
            admin.get(f"{WORKDAYS}/{scenario.day_other_branch}/report").status_code
            == 404
        )
        assert other.get(scenario.report).status_code == 404


def test_journal_filters_and_corrections_never_reduce_earnings(
    app, scenario, session_factory
):
    with session_factory.begin() as session:
        admin_id = session.scalar(select(Account.id).where(Account.role == Role.ADMIN))
        late = WorkdayViolation(
            organization_id=scenario.organization_id,
            workday_id=scenario.day_id,
            kind="late",
            basis="work_shift_snapshot",
            observed_at=scenario.starts,
            late_seconds=300,
            confirmed_at=scenario.ends,
            confirmed_by_account_id=admin_id,
            confirmation_reason="синтетическая проверка",
        )
        session.add(late)
        session.flush()
        session.add(
            WorkdayCorrection(
                organization_id=scenario.organization_id,
                workday_id=scenario.day_id,
                violation_id=late.id,
                amount_kopecks=20_000,
                proposed_at=scenario.ends,
                proposed_by_account_id=admin_id,
            )
        )
    with TestClient(app) as master, TestClient(app) as admin:
        login(master, scenario)
        login(admin, scenario, Role.ADMIN)
        edit = {
            "services_complete": True,
            "tips_kopecks": 0,
            "manual_services": [
                {
                    "occurrence_id": str(uuid4()),
                    "client_id": str(uuid4()),
                    "name": NAME,
                    "quantity": 1,
                    "category": "haircut",
                    "gross_kopecks": 120_000,
                }
            ],
        }
        prepared = preview(master, scenario, edit)
        assert prepared["snapshot"]["corrections"][0]["amount_kopecks"] == 20_000
        assert prepared["snapshot"]["totals"]["earnings_kopecks"] == 54_000
        result = master.post(scenario.report + "/confirm", json=command(edit, prepared))
        assert result.status_code == 200, result.json()
        audit = admin.get(
            WORKDAYS,
            params={
                "workday_state": "ended",
                "badge": "false",
                "report_state": "complete",
                "lateness": "confirmed",
                "discrepancies": "false",
            },
        )
        assert audit.status_code == 200, audit.json()
        assert [item["id"] for item in audit.json()] == [str(scenario.day_id)]
        assert audit.json()[0]["corrections"][0]["state"] == "proposed"
        assert audit.json()[0]["totals"]["earnings_kopecks"] == 54_000
        search = admin.get(WORKDAYS, params={"branch_id": str(scenario.branch_other)})
        assert search.json() == []
        own = master.get(WORKDAYS, params={"employee_id": str(scenario.employee_other)})
        assert own.json() == []
