from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from barberopt.auth.models import Account, Role
from barberopt.auth.security import password_hasher
from barberopt.bootstrap import DEMO_ACCOUNTS, bootstrap_demo
from barberopt.config import Settings
from barberopt.integrations.dikidi_control.models import DikidiConnection
from barberopt.integrations.dikidi_data.contracts import (
    MOSCOW,
    Observation,
    Section,
    ServiceLine,
    ServiceObservation,
    VisitObservation,
)
from barberopt.integrations.dikidi_data.models import DikidiVisit
from barberopt.integrations.dikidi_data.sync import apply_observation, bind_employee
from barberopt.inventory.camouflage_procedure_models import (
    InventoryCamouflagePosting,
    InventoryCamouflageProcedure,
    InventoryCamouflageRule,
)
from barberopt.inventory.configuration import ensure_default_locations
from barberopt.inventory.ledger import OpeningAmount, post_opening
from barberopt.inventory.models import (
    InventoryBalance,
    InventoryCategory,
    InventoryOperation,
    InventoryProduct,
)
from barberopt.main import create_app
from barberopt.organizations.models import Branch, Organization
from barberopt.staff.models import Employee, EmployeeBranch

API = "/api/v1/inventory/camouflage"
HEADERS = {"X-Barberopt-Request": "1"}
OTHER_MASTER = "camouflage-other@barberopt.test"


@dataclass(frozen=True)
class Scenario:
    organization_id: UUID
    branch: UUID
    second_branch: UUID
    foreign_branch: UUID
    closed: UUID
    common: UUID
    employee_id: UUID
    another_employee_id: UUID
    dye40: UUID
    dye60: UUID
    developer_ac: UUID
    developer_kondor: UUID
    foreign_developer: UUID
    password: str = field(repr=False)


@pytest.fixture
def scenario(session_factory):
    password = token_urlsafe(27)
    with session_factory.begin() as session:
        org = bootstrap_demo(session, password)
        branch, second = session.scalars(
            select(Branch).where(Branch.organization_id == org.id).order_by(Branch.code)
        ).all()
        owner = session.scalar(
            select(Account).where(
                Account.organization_id == org.id, Account.role == Role.OWNER
            )
        )
        master = session.scalar(
            select(Account).where(
                Account.organization_id == org.id, Account.role == Role.MASTER
            )
        )
        another_employee = Employee(
            organization_id=org.id, name="тестовый второй мастер"
        )
        foreign_org = Organization(
            name="тестовая вторая сеть", slug="camouflage-test-other"
        )
        session.add_all((another_employee, foreign_org))
        session.flush()
        foreign_branch = Branch(
            organization_id=foreign_org.id, name="чужой филиал", code="other"
        )
        other = Account(
            organization_id=org.id,
            email=OTHER_MASTER,
            password_hash=password_hasher.hash(password),
            role=Role.MASTER,
            employee_id=another_employee.id,
        )
        category = InventoryCategory(
            name="синтетический камуфляж", organization_id=org.id
        )
        foreign_category = InventoryCategory(
            name="чужой ассортимент", organization_id=foreign_org.id
        )
        session.add_all(
            (
                other,
                foreign_branch,
                category,
                foreign_category,
                EmployeeBranch(
                    organization_id=org.id,
                    branch_id=branch.id,
                    employee_id=another_employee.id,
                ),
            )
        )
        session.flush()

        def product(category, system, component, capacity, variant=None):
            return InventoryProduct(
                organization_id=category.organization_id,
                category_id=category.id,
                name=f"тестовый {system} {component}",
                purpose="both",
                stock_unit="туба" if component == "dye" else "флакон",
                variant=variant,
                camouflage_system=system,
                camouflage_component=component,
                container_capacity_ml=capacity,
            )

        ac_dye = product(category, "american_crew", "dye", 40, "2/3")
        kondor_dye = product(category, "kondor", "dye", 60, "№ 2")
        ac_developer = product(category, "american_crew", "developer", 500)
        kondor_developer = product(category, "kondor", "developer", 500)
        foreign_developer = product(foreign_category, "american_crew", "developer", 500)
        products = (ac_dye, kondor_dye, ac_developer, kondor_developer)
        session.add_all((*products, foreign_developer))
        closed, common = ensure_default_locations(
            session, organization_id=org.id, branch_id=branch.id
        )
        session.flush()
        post_opening(
            session,
            owner,
            key="procedure-test-opening",
            amounts=[
                OpeningAmount(
                    location_id=place.id, product_id=item.id, quantity=quantity
                )
                for place, quantity in ((closed, 5), (common, 0))
                for item in products
            ],
            reason="изолированный тест",
        )
        return Scenario(
            org.id,
            branch.id,
            second.id,
            foreign_branch.id,
            closed.id,
            common.id,
            master.employee_id,
            another_employee.id,
            ac_dye.id,
            kondor_dye.id,
            ac_developer.id,
            kondor_developer.id,
            foreign_developer.id,
            password,
        )


@pytest.fixture
def app(postgres_url):
    return create_app(Settings(database_url=postgres_url, environment="local"))


def login(client, seed, role=Role.MASTER, *, email=None):
    client.headers.update(HEADERS)
    response = client.post(
        "/api/v1/auth/login",
        json={"email": email or DEMO_ACCOUNTS[role], "password": seed.password},
    )
    assert response.status_code == 200


def draft(seed, *, kind="beard", system="american_crew", price=150_000, opening=None):
    dye, developer = (
        (seed.dye40, seed.developer_ac)
        if system == "american_crew"
        else (seed.dye60, seed.developer_kondor)
    )
    return {
        "occurrence_id": str(uuid4()),
        "branch_id": str(seed.branch),
        "occurred_at": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        "procedure_kind": kind,
        "system": system,
        "dye_product_id": str(dye),
        "developer_product_id": str(developer),
        "service_price_kopecks": price,
        "opening": opening or {},
    }


def preview(client, procedure):
    response = client.post(API + "/procedures/preview", json=procedure)
    assert response.status_code == 200, response.json()
    return response.json()


def confirm(client, procedure, token, *, performed=True, received=True):
    return client.post(
        API + "/procedures/confirm",
        json={
            "procedure": procedure,
            "preview_token": token,
            "actually_performed": performed,
            "physical_receipt_confirmed": received,
        },
    )


def measure(session_factory, scenario, product_id):
    with session_factory() as session:
        return tuple(
            session.get(
                InventoryBalance,
                (scenario.organization_id, scenario.branch, place, product_id),
            ).quantity
            for place in (scenario.closed, scenario.common)
        )


def records(session_factory):
    with session_factory() as session:
        return tuple(
            session.scalar(select(func.count()).select_from(table))
            for table in (
                InventoryCamouflageProcedure,
                InventoryCamouflagePosting,
                InventoryOperation,
            )
        )


def rule_input(*, ml=70, deduction=50_000, rate=4_500):
    return {
        "head_dye_ml": ml,
        "head_developer_ml": ml,
        "beard_dye_ml": 15,
        "beard_developer_ml": 15,
        "fixed_deduction_kopecks": deduction,
        "reward_rate_bps": rate,
    }


def test_head_combined_open_and_second_partial_package(app, scenario, session_factory):
    with TestClient(app) as client:
        login(client, scenario)
        head = draft(
            scenario,
            kind="head",
            price=200_000,
            opening={"dye_packages": 2, "developer_packages": 1},
        )
        plan = preview(client, head)
        assert plan["can_post"] is True
        assert records(session_factory) == (0, 0, 1)
        unreceived = confirm(client, head, plan["preview_token"], received=False)
        assert unreceived.status_code == 422
        assert (
            unreceived.json()["error"]["code"]
            == "camouflage_receipt_confirmation_required"
        )
        assert records(session_factory) == (0, 0, 1)
        result = confirm(client, head, plan["preview_token"])
        assert result.status_code == 200, result.json()
        row = result.json()
        assert row["status"] == "posted"
        assert row["shade"] == "2/3"
        assert row["reward"]["reward_kopecks"] == 67_500
        assert row["rule"]["dye_ml"] == row["rule"]["developer_ml"] == 70
        assert measure(session_factory, scenario, scenario.dye40) == (3, 1)
        assert measure(session_factory, scenario, scenario.developer_ac) == (4, 1)
        assert records(session_factory) == (1, 1, 2)
        row_dye = client.get(
            API + "/stock",
            params={
                "branch_id": str(scenario.branch),
                "product_id": str(scenario.dye40),
            },
        ).json()[0]
        row_dev = client.get(
            API + "/stock",
            params={
                "branch_id": str(scenario.branch),
                "product_id": str(scenario.developer_ac),
            },
        ).json()[0]
        assert [package["remaining_ml"] for package in row_dye["packages"]] == [10]
        assert [package["remaining_ml"] for package in row_dev["packages"]] == [430]

        # A second head preview exposes the exact remaining ml without another opening.
        head2 = draft(scenario, kind="head", price=200_000)
        shortage = preview(client, head2)["shortages"]
        assert len(shortage) == 1
        assert shortage[0]["product_id"] == str(scenario.dye40)
        assert shortage[0]["available_ml"] == 10
        assert shortage[0]["missing_ml"] == 60
        assert shortage[0]["closed_packages"] == 3
        assert confirm(client, head, "0" * 64).json() == row
        assert records(session_factory) == (1, 1, 2)
        assert (
            confirm(
                client, {**head, "service_price_kopecks": 220_000}, "0" * 64
            ).status_code
            == 409
        )

        groups = client.get(
            API + "/consumption",
            params={
                "employee_id": str(scenario.employee_id),
                "branch_id": str(scenario.branch),
                "since": head["occurred_at"],
                "system": "american_crew",
                "procedure_kind": "head",
            },
        )
        assert groups.status_code == 200
        assert groups.json() == [
            {
                "branch_id": str(scenario.branch),
                "employee_id": str(scenario.employee_id),
                "system": "american_crew",
                "procedure_kind": "head",
                "dye_product_id": str(scenario.dye40),
                "shade": "2/3",
                "procedures": 1,
                "normative_dye_ml": 70,
                "normative_developer_ml": 70,
            }
        ]
        assert client.get("/openapi.json").json()["paths"][API + "/procedures/confirm"][
            "post"
        ]


def test_shortage_keeps_fact_and_reconciliation_preserves_version(
    app, scenario, session_factory
):
    with TestClient(app) as master, TestClient(app) as owner:
        login(master, scenario)
        login(owner, scenario, Role.OWNER)
        head = draft(scenario, kind="head", opening={"dye_packages": 2})
        plan = preview(master, head)
        assert plan["can_post"] is False
        assert plan["shortages"][0]["product_id"] == str(scenario.developer_ac)
        assert plan["shortages"][0]["missing_ml"] == 70
        response = confirm(master, head, plan["preview_token"])
        assert response.status_code == 200, response.json()
        waiting = response.json()
        assert waiting["status"] == "reconciliation_required"
        assert waiting["initial_shortages"] == plan["shortages"]
        assert waiting["initial_opening"] == {
            "dye_packages": 2,
            "developer_packages": 0,
        }
        assert master.get(API + f"/procedures/{waiting['id']}").json() == waiting
        assert waiting["posting"] is None
        assert measure(session_factory, scenario, scenario.dye40) == (5, 0)
        assert measure(session_factory, scenario, scenario.developer_ac) == (5, 0)
        assert records(session_factory) == (1, 0, 1)
        assert master.get(API + "/consumption").json() == []
        assert master.get(
            API + "/procedures", params={"status": "reconciliation_required"}
        ).json() == [waiting]

        url = API + "/rules/american_crew/versions"
        assert master.post(url, json=rule_input(ml=60, rate=5_000)).status_code == 403
        updated = owner.post(url, json=rule_input(ml=60, rate=5_000)).json()
        assert updated["version"] == 2
        assert owner.post(url, json=rule_input(ml=60, rate=5_000)).json() == updated
        assert [row["version"] for row in owner.get(url).json()] == [2, 1]
        assert preview(master, draft(scenario, kind="head"))["rule"]["dye_ml"] == 60

        link = API + f"/procedures/{waiting['id']}/reconciliation"
        still_waiting = owner.post(link + "/preview", json={}).json()
        assert still_waiting["can_post"] is False
        refusal = owner.post(
            link,
            json={
                "preview_token": still_waiting["preview_token"],
                "reason": "контроль нехватки",
            },
        )
        assert refusal.status_code == 409
        assert refusal.json()["error"]["code"] == "camouflage_reconciliation_pending"
        assert records(session_factory) == (1, 0, 1)

        opening = {"dye_packages": 2, "developer_packages": 1}
        fresh = owner.post(link + "/preview", json=opening)
        assert fresh.status_code == 200, fresh.json()
        current = fresh.json()
        assert current["can_post"] is True
        assert current["rule"] == waiting["rule"]
        assert current["reward"] == waiting["reward"]
        command = {
            "opening": opening,
            "physical_receipt_confirmed": True,
            "preview_token": current["preview_token"],
            "reason": "физическое получение подтверждено",
        }
        assert (
            owner.post(
                link, json={**command, "physical_receipt_confirmed": False}
            ).status_code
            == 422
        )
        assert records(session_factory) == (1, 0, 1)
        settled = owner.post(link, json=command)
        assert settled.status_code == 200, settled.json()
        row = settled.json()
        assert row["status"] == "posted"
        assert row["posting"]["reason"] == command["reason"]
        assert row["initial_opening"] == waiting["initial_opening"]
        assert row["rule"] == waiting["rule"] and row["reward"] == waiting["reward"]
        assert confirm(master, head, "0" * 64).json() == row
        assert owner.post(link, json=command).json() == row
        assert records(session_factory) == (1, 1, 2)
        assert measure(session_factory, scenario, scenario.dye40) == (3, 1)
        assert measure(session_factory, scenario, scenario.developer_ac) == (4, 1)


def test_current_rule_change_makes_confirmation_preview_stale(
    app, scenario, session_factory
):
    with TestClient(app) as master, TestClient(app) as owner:
        login(master, scenario)
        login(owner, scenario, Role.OWNER)
        beard = draft(
            scenario,
            system="kondor",
            price=None,
            opening={"dye_packages": 1, "developer_packages": 1},
        )
        previous = preview(master, beard)
        newer = owner.post(
            API + "/rules/kondor/versions",
            json=rule_input(deduction=30_000, rate=5_000),
        )
        assert newer.status_code == 201
        rejected = confirm(master, beard, previous["preview_token"])
        assert rejected.status_code == 409
        assert rejected.json()["error"]["code"] == "camouflage_stale_preview"
        assert records(session_factory) == (0, 0, 1)

        current = preview(master, beard)
        response = confirm(master, beard, current["preview_token"])
        assert response.status_code == 200, response.json()
        assert response.json()["reward"]["status"] == "unknown_price"
        assert response.json()["reward"]["reward_kopecks"] is None
        assert response.json()["rule"]["version"] == 2
        assert measure(session_factory, scenario, scenario.dye60) == (4, 1)
        assert measure(session_factory, scenario, scenario.developer_kondor) == (4, 1)
        extra = preview(master, draft(scenario, system="kondor", kind="head"))
        shortage = {item["product_id"]: item for item in extra["shortages"]}
        assert shortage[str(scenario.dye60)]["available_ml"] == 45

        # 0.5 kopecks is rounded up and validated by the persisted result constraint.
        paid = draft(scenario, system="kondor", price=30_001)
        response = confirm(
            master, paid, preview(master, paid)["preview_token"], received=False
        )
        assert response.status_code == 200
        assert response.json()["reward"]["reward_kopecks"] == 1


def test_concurrent_masters_serialize_stock_and_same_fact(
    app, scenario, session_factory
):
    with TestClient(app) as first, TestClient(app) as second:
        login(first, scenario)
        login(second, scenario, email=OTHER_MASTER)
        primer = draft(scenario, opening={"dye_packages": 1, "developer_packages": 1})
        assert (
            confirm(first, primer, preview(first, primer)["preview_token"]).status_code
            == 200
        )
        inputs = (draft(scenario), draft(scenario))
        tokens = [
            preview(client, body)["preview_token"]
            for client, body in zip((first, second), inputs)
        ]
        gate = Barrier(2)

        def spend(client, body, token):
            gate.wait(timeout=10)
            return confirm(client, body, token)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = (
                pool.submit(spend, first, inputs[0], tokens[0]),
                pool.submit(spend, second, inputs[1], tokens[1]),
            )
            results = [job.result(timeout=30) for job in futures]
        assert sorted(result.status_code for result in results) == [200, 409]
        loser = 0 if results[0].status_code == 409 else 1
        assert results[loser].json()["error"]["code"] == "camouflage_stale_preview"
        assert records(session_factory) == (2, 2, 3)
        assert measure(session_factory, scenario, scenario.dye40) == (4, 1)
        client = (first, second)[loser]
        existing = preview(client, inputs[loser])
        assert existing["shortages"][0]["available_ml"] == 10

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = [
                pool.submit(spend, client, inputs[loser], existing["preview_token"])
                for _ in range(2)
            ]
            views = [call.result(timeout=30) for call in responses]
        assert views[0].status_code == views[1].status_code == 200
        assert views[0].json() == views[1].json()
        assert views[0].json()["status"] == "reconciliation_required"
        assert records(session_factory) == (3, 2, 3)


def _observe_visits(session_factory, seed):
    project, employee = "19001", "synthetic-master"
    start = datetime.now(UTC) - timedelta(hours=2)
    day = start.astimezone(MOSCOW).date()
    service = ServiceObservation(
        "service-ac-beard", "синтетическая услуга", price_minor=150_000
    )
    lines = (ServiceLine(service.name, service.external_id),) * 2
    statuses = ("planned", "cancelled", "no_show", "unknown", "arrived")
    visits = tuple(
        VisitObservation(
            status + "-visit",
            employee,
            start,
            status=status,
            status_observed=True,
            services=lines,
            services_complete=True,
        )
        for status in statuses
    )
    arrived = visits[-1]
    snapshot = Observation(
        project,
        day,
        day,
        services=Section("complete", (service,)),
        visits=Section(
            "complete",
            (
                *visits,
                replace(arrived, external_id="single-visit", services=lines[:1]),
                replace(
                    arrived, external_id="incomplete-visit", services_complete=False
                ),
                replace(arrived, external_id="empty-visit", services=()),
                replace(
                    arrived,
                    external_id="aggregate-visit",
                    services=(replace(lines[0], quantity=2),),
                ),
            ),
        ),
    )
    with session_factory.begin() as session:
        connection = DikidiConnection(
            organization_id=seed.organization_id,
            branch_id=seed.branch,
            project_id=project,
        )
        other = DikidiConnection(
            organization_id=seed.organization_id,
            branch_id=seed.second_branch,
            project_id="19002",
        )
        session.add_all((connection, other))
        bind_employee(
            session,
            organization_id=seed.organization_id,
            branch_id=seed.branch,
            project_id=project,
            employee_external_id=employee,
            employee_id=seed.employee_id,
        )
        for _ in range(2):
            applied = apply_observation(
                session,
                organization_id=seed.organization_id,
                branch_id=seed.branch,
                observation=snapshot,
            )
            assert applied.status in {"success", "partial"}
        return connection.id, other.id, service.external_id, snapshot


def test_dikidi_occurrences_are_separate_and_only_explicitly_confirmed(
    app, scenario, session_factory
):
    connection, other, service, snapshot = _observe_visits(session_factory, scenario)
    assert records(session_factory) == (0, 0, 1)
    with TestClient(app) as master, TestClient(app) as owner:
        login(master, scenario)
        login(owner, scenario, Role.OWNER)
        body = draft(scenario)
        ref = {
            "connection_id": str(connection),
            "external_visit_id": "arrived-visit",
            "external_service_id": service,
            "service_ordinal": 1,
        }
        request = {**body, "dikidi": ref}
        assert (
            master.post(API + "/procedures/preview", json=request).json()["error"][
                "code"
            ]
            == "camouflage_mapping_required"
        )

        mapping = {
            "connection_id": str(connection),
            "external_service_id": service,
            "system": "american_crew",
            "procedure_kind": "beard",
        }
        assert master.put(API + "/dikidi-mappings", json=mapping).status_code == 403
        updated = owner.put(API + "/dikidi-mappings", json=mapping)
        assert updated.status_code == 200, updated.json()
        assert updated.json()["project_id"] == "19001"
        assert (
            owner.put(
                API + "/dikidi-mappings", json={**mapping, "connection_id": str(other)}
            ).status_code
            == 404
        )
        assert (
            master.post(
                API + "/procedures/preview",
                json={**request, "dikidi": {**ref, "connection_id": str(other)}},
            ).status_code
            == 403
        )

        for status in ("cancelled", "no_show"):
            result = master.post(
                API + "/procedures/preview",
                json={
                    **request,
                    "dikidi": {**ref, "external_visit_id": status + "-visit"},
                },
            )
            assert result.status_code == 409
            assert result.json()["error"]["code"] == "camouflage_visit_conflict"
        for status in ("planned", "unknown", "arrived"):
            item = {
                **request,
                "dikidi": {**ref, "external_visit_id": status + "-visit"},
            }
            plan = preview(master, item)
            assert (
                confirm(
                    master, item, plan["preview_token"], performed=False
                ).status_code
                == 422
            )

        missing_shade = {
            key: value for key, value in request.items() if key != "dye_product_id"
        }
        assert (
            master.post(API + "/procedures/preview", json=missing_shade).status_code
            == 422
        )
        assert records(session_factory) == (0, 0, 1)

        for external_visit_id, service_ordinal, error in (
            ("single-visit", 2, "camouflage_line_unavailable"),
            ("arrived-visit", 3, "camouflage_line_unavailable"),
            ("empty-visit", 1, "camouflage_line_unavailable"),
            ("incomplete-visit", 1, "camouflage_composition_unconfirmed"),
            ("aggregate-visit", 1, "camouflage_composition_unconfirmed"),
        ):
            item = {
                **request,
                "dikidi": {
                    **ref,
                    "external_visit_id": external_visit_id,
                    "service_ordinal": service_ordinal,
                },
            }
            response = master.post(API + "/procedures/preview", json=item)
            assert response.status_code == 409, response.json()
            assert response.json()["error"]["code"] == error

        # A caller cannot invent a new CRM slot by changing either UUID.
        single_ref = {**ref, "external_visit_id": "single-visit"}
        single = {
            **draft(scenario, opening={"dye_packages": 2, "developer_packages": 1}),
            "dikidi": single_ref,
        }
        initial = confirm(master, single, preview(master, single)["preview_token"])
        assert initial.status_code == 200 and initial.json()["status"] == "posted"
        assert initial.json()["dikidi"]["service_ordinal"] == 1
        assert UUID(initial.json()["dikidi"]["line_id"]).version == 5
        assert records(session_factory) == (1, 1, 2)
        assert measure(session_factory, scenario, scenario.dye40) == (3, 2)

        changed = replace(
            snapshot,
            captured_at=snapshot.captured_at + timedelta(seconds=1),
            visits=replace(
                snapshot.visits,
                rows=tuple(
                    replace(visit, amount_minor=150_000)
                    if visit.external_id == "single-visit"
                    else visit
                    for visit in snapshot.visits.rows
                ),
            ),
        )
        with session_factory.begin() as session:
            for _ in range(2):
                applied = apply_observation(
                    session,
                    organization_id=scenario.organization_id,
                    branch_id=scenario.branch,
                    observation=changed,
                )
                assert applied.status in {"success", "partial"}
            revision = session.get(
                DikidiVisit, (applied.source_id, "single-visit")
            ).revision
            assert revision > initial.json()["dikidi"]["visit_revision"]
        assert records(session_factory) == (1, 1, 2)
        repeated = {**draft(scenario), "dikidi": single_ref}
        invented_id = {**repeated, "dikidi": {**single_ref, "line_id": str(uuid4())}}
        assert (
            master.post(API + "/procedures/preview", json=invented_id).status_code
            == 422
        )
        duplicate = confirm(
            master, repeated, preview(master, repeated)["preview_token"]
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["error"]["code"] == "camouflage_line_conflict"
        assert confirm(master, single, "0" * 64).json() == initial.json()
        assert records(session_factory) == (1, 1, 2)
        assert measure(session_factory, scenario, scenario.dye40) == (3, 2)

        first = confirm(master, request, preview(master, request)["preview_token"])
        assert first.status_code == 200 and first.json()["status"] == "posted"
        assert first.json()["dikidi"]["service_ordinal"] == 1
        second = {**draft(scenario), "dikidi": {**ref, "service_ordinal": 2}}
        saved = confirm(master, second, preview(master, second)["preview_token"])
        assert saved.status_code == 200 and saved.json()["status"] == "posted"
        assert saved.json()["id"] != first.json()["id"]
        assert saved.json()["dikidi"]["line_id"] != first.json()["dikidi"]["line_id"]
        assert saved.json()["dikidi"]["service_ordinal"] == 2
        assert saved.json()["dikidi"]["external_visit_id"] == ref["external_visit_id"]
        assert records(session_factory) == (3, 3, 4)

        cancelled = replace(
            changed,
            captured_at=changed.captured_at + timedelta(seconds=1),
            visits=replace(
                snapshot.visits,
                rows=tuple(
                    replace(visit, status="cancelled")
                    if visit.external_id == "arrived-visit"
                    else visit
                    for visit in snapshot.visits.rows
                ),
            ),
        )
        with session_factory.begin() as session:
            applied = apply_observation(
                session,
                organization_id=scenario.organization_id,
                branch_id=scenario.branch,
                observation=cancelled,
            )
            assert applied.status in {"success", "partial"}
        assert records(session_factory) == (3, 3, 4)
        assert confirm(master, request, "0" * 64).json() == first.json()


def test_dikidi_addition_requires_preserving_all_confirmed_slots(
    app, scenario, session_factory
):
    connection, _, service_a, snapshot = _observe_visits(session_factory, scenario)
    selected = next(
        visit for visit in snapshot.visits.rows if visit.external_id == "single-visit"
    )
    line_a = selected.services[0]
    new_service = ServiceObservation(
        "service-ac-beard-added", "вторая синтетическая услуга"
    )
    line_b = ServiceLine(new_service.name, new_service.external_id)

    def revise_visit(services, seconds):
        updated = replace(
            snapshot,
            captured_at=snapshot.captured_at + timedelta(seconds=seconds),
            services=replace(
                snapshot.services, rows=(*snapshot.services.rows, new_service)
            ),
            visits=replace(
                snapshot.visits,
                rows=tuple(
                    replace(visit, services=services)
                    if visit.external_id == "single-visit"
                    else visit
                    for visit in snapshot.visits.rows
                ),
            ),
        )
        with session_factory.begin() as session:
            applied = apply_observation(
                session,
                organization_id=scenario.organization_id,
                branch_id=scenario.branch,
                observation=updated,
            )
            assert applied.status in {"success", "partial"}

    with TestClient(app) as master, TestClient(app) as owner:
        login(master, scenario)
        login(owner, scenario, Role.OWNER)
        mapping = {
            "connection_id": str(connection),
            "external_service_id": service_a,
            "system": "american_crew",
            "procedure_kind": "beard",
        }
        assert owner.put(API + "/dikidi-mappings", json=mapping).status_code == 200
        link = {
            "connection_id": str(connection),
            "external_service_id": service_a,
            "external_visit_id": "single-visit",
            "service_ordinal": 1,
        }
        original = {
            **draft(scenario, opening={"dye_packages": 1, "developer_packages": 1}),
            "dikidi": link,
        }
        first = confirm(master, original, preview(master, original)["preview_token"])
        assert first.status_code == 200 and first.json()["status"] == "posted"
        assert records(session_factory) == (1, 1, 2)

        def volume(product_id):
            response = master.get(
                API + "/stock",
                params={
                    "branch_id": str(scenario.branch),
                    "product_id": str(product_id),
                },
            )
            assert response.status_code == 200
            return response.json()[0]["remaining_ml"]

        assert (volume(scenario.dye40), volume(scenario.developer_ac)) == (25, 485)
        revise_visit((line_b,), 1)
        assert (
            owner.put(
                API + "/dikidi-mappings",
                json={**mapping, "external_service_id": new_service.external_id},
            ).status_code
            == 200
        )
        addition = {
            **draft(scenario),
            "dikidi": {**link, "external_service_id": new_service.external_id},
        }
        for composition, seconds in (
            ((line_b,), 1),
            ((line_b, replace(line_a, quantity=2)), 2),
        ):
            revise_visit(composition, seconds)
            rejected = confirm(
                master, addition, preview(master, addition)["preview_token"]
            )
            assert rejected.status_code == 409, rejected.json()
            assert (
                rejected.json()["error"]["code"] == "camouflage_composition_unconfirmed"
            )
            assert records(session_factory) == (1, 1, 2)
            assert (volume(scenario.dye40), volume(scenario.developer_ac)) == (25, 485)
            assert confirm(master, original, "0" * 64).json() == first.json()

        # A distinct line must explicitly replace the earlier observed group quantity.
        revise_visit((line_b, replace(line_a, quantity=1)), 3)
        added = confirm(master, addition, preview(master, addition)["preview_token"])
        assert added.status_code == 200, added.json()
        assert added.json()["status"] == "posted"
        assert records(session_factory) == (2, 2, 3)
        assert (volume(scenario.dye40), volume(scenario.developer_ac)) == (10, 470)


def test_roles_and_product_scope(app, scenario, session_factory):
    with (
        TestClient(app) as master,
        TestClient(app) as outsider,
        TestClient(app) as admin,
    ):
        login(master, scenario)
        login(outsider, scenario, email=OTHER_MASTER)
        login(admin, scenario, Role.ADMIN)
        body = draft(scenario)
        url = API + "/procedures/preview"
        assert admin.post(url, json=body).status_code == 403
        for system, kind, price, reward in (
            ("kondor", "beard", 100_000, 31_500),
            ("kondor", "head", 150_000, 54_000),
            ("american_crew", "beard", 150_000, 45_000),
            ("american_crew", "head", 200_000, 67_500),
        ):
            result = master.post(
                API + "/reward/preview",
                json={
                    "system": system,
                    "procedure_kind": kind,
                    "service_price_kopecks": price,
                },
            )
            assert result.status_code == 200
            assert result.json()["reward"]["reward_kopecks"] == reward
        assert (
            admin.post(API + "/rules/kondor/versions", json=rule_input()).status_code
            == 403
        )
        assert (
            outsider.post(
                url, json={**body, "branch_id": str(scenario.second_branch)}
            ).status_code
            == 403
        )
        assert (
            master.post(
                url, json={**body, "branch_id": str(scenario.foreign_branch)}
            ).status_code
            == 403
        )
        assert master.post(
            url, json={**body, "developer_product_id": str(scenario.foreign_developer)}
        ).status_code in (403, 404, 422)
        assert master.post(
            url, json={**body, "developer_product_id": str(scenario.developer_kondor)}
        ).status_code in (409, 422)
        assert (
            master.post(url, json={**body, "service_price_kopecks": 999.5}).status_code
            == 422
        )
        assert records(session_factory) == (0, 0, 1)
        low_price = {**body, "service_price_kopecks": 49_999}
        saved = confirm(
            master, low_price, preview(master, low_price)["preview_token"]
        ).json()
        assert saved["status"] == "reconciliation_required"
        assert saved["reward"] == {
            "status": "owner_decision",
            "service_price_kopecks": 49_999,
            "reward_kopecks": None,
        }
        assert outsider.get(API + f"/procedures/{saved['id']}").status_code == 404
        assert outsider.get(API + "/procedures").json() == []
        assert (
            outsider.get(
                API + "/consumption", params={"employee_id": str(scenario.employee_id)}
            ).status_code
            == 403
        )
        with session_factory() as session:
            assert (
                session.scalar(
                    select(func.count()).select_from(InventoryCamouflageRule)
                )
                == 1
            )
