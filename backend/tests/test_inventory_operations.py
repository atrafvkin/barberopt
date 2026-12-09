import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter
from sqlalchemy import func, select

from barberopt.auth.dependencies import SESSION_COOKIE
from barberopt.auth.models import Account, AccountBranch, Role
from barberopt.auth.security import password_hasher
from barberopt.bootstrap import DEMO_ACCOUNTS, bootstrap_demo
from barberopt.config import Settings
from barberopt.errors import APIError
from barberopt.inventory.access import lock_inventory
from barberopt.inventory.ledger import (
    OpeningAmount,
    post_opening,
    post_operation,
    preview_operation,
)
from barberopt.inventory.models import (
    InventoryAdminGrant,
    InventoryBalance,
    InventoryBranchSettings,
    InventoryCategory,
    InventoryLocation,
    InventoryMovement,
    InventoryOperation,
    InventoryProduct,
    InventoryStockPolicy,
)
from barberopt.inventory.operations_schemas import OperationInput, PostOperation
from barberopt.main import create_app
from barberopt.organizations.models import Branch, Organization
from barberopt.staff.models import Employee, EmployeeBranch

API = "/api/v1/inventory"
HEADERS = {"X-Barberopt-Request": "1"}
operation_type = TypeAdapter(OperationInput)


@dataclass(frozen=True)
class Scenario:
    organization: UUID
    owner: UUID
    admin: UUID
    master: UUID
    employee: UUID
    first: UUID
    second: UUID
    foreign: UUID
    closed: UUID
    common: UUID
    chair: UUID
    other_chair: UUID
    other_closed: UUID
    category: UUID
    sale: UUID
    work: UUID
    password: str = field(repr=False)


@pytest.fixture
def scenario(session_factory):
    password = token_urlsafe(24)
    with session_factory.begin() as session:
        org = bootstrap_demo(session, password)
        first, second = session.scalars(
            select(Branch).where(Branch.organization_id == org.id).order_by(Branch.code)
        ).all()
        owner, admin, master = [
            session.scalar(select(Account).where(Account.email == DEMO_ACCOUNTS[role]))
            for role in (Role.OWNER, Role.ADMIN, Role.MASTER)
        ]
        other_org = Organization(
            name="синтетическая другая организация", slug="inventory-other"
        )
        session.add(other_org)
        session.flush()
        foreign = Branch(
            name="другой филиал", code="other", organization_id=other_org.id
        )
        category = InventoryCategory(
            name="синтетический ассортимент", organization_id=org.id
        )
        session.add_all((foreign, category))
        session.flush()

        def place(branch, kind, name):
            return InventoryLocation(
                organization_id=branch.organization_id,
                branch_id=branch.id,
                kind=kind,
                name=name,
            )

        closed, common, chair, other_chair, other_closed = (
            place(first, "closed", "основной склад"),
            place(first, "common", "общая зона"),
            place(first, "chair", "демо кресло 1"),
            place(first, "chair", "демо кресло 2"),
            place(second, "closed", "основной склад"),
        )
        other_common = place(second, "common", "общая зона")
        foreign_closed = place(foreign, "closed", "закрытый склад")
        sale = InventoryProduct(
            organization_id=org.id,
            category_id=category.id,
            name="синтетическая туба",
            stock_unit="туба",
            purchase_unit="коробка",
            purchase_factor=3,
            purpose="both",
        )
        work = InventoryProduct(
            organization_id=org.id,
            category_id=category.id,
            name="синтетическая пачка",
            stock_unit="пачка",
            purchase_factor=1,
            purpose="work",
        )
        session.add_all(
            (
                closed,
                common,
                chair,
                other_chair,
                other_closed,
                other_common,
                foreign_closed,
                sale,
                work,
            )
        )
        session.flush()
        return Scenario(
            org.id,
            owner.id,
            admin.id,
            master.id,
            master.employee_id,
            first.id,
            second.id,
            foreign.id,
            closed.id,
            common.id,
            chair.id,
            other_chair.id,
            other_closed.id,
            category.id,
            sale.id,
            work.id,
            password,
        )


@pytest.fixture
def client(postgres_url):
    with TestClient(
        create_app(Settings(database_url=postgres_url, environment="local"))
    ) as test:
        yield test


def login(client, seed, role, *, email=None):
    response = client.post(
        "/api/v1/auth/login",
        json={"email": email or DEMO_ACCOUNTS[role], "password": seed.password},
        headers=HEADERS,
    )
    assert response.status_code == 200


def receipt(branch, *lines):
    return {
        "kind": "receipt",
        "branch_id": str(branch),
        "lines": [
            {"product_id": str(product), "quantity": quantity, "unit": unit}
            for product, quantity, unit in lines
        ],
    }


def location_operation(kind, seed, location, *, quantity=1, product=None):
    return {
        "kind": kind,
        "branch_id": str(seed.first),
        "location_id": str(location),
        "product_id": str(product or seed.sale),
        "quantity": quantity,
    }


def count(client, *lines):
    return {
        "kind": "count",
        "reason": "синтетическая физическая проверка",
        "lines": [
            {
                "location_id": str(location),
                "product_id": str(product),
                "actual_quantity": actual,
                "expected_version": balance(client, location, product)["version"],
            }
            for location, product, actual in lines
        ],
    }


def preview(client, operation):
    response = client.post(API + "/operations/preview", json=operation, headers=HEADERS)
    assert response.status_code == 200, response.json()
    return response.json()


def post(client, operation, prepared, *, key=None, acknowledge=False):
    return client.post(
        API + "/operations",
        json={
            "operation": operation,
            "preview_token": prepared["preview_token"],
            "key": key or str(uuid4()),
            "acknowledge_recent": acknowledge,
        },
        headers=HEADERS,
    )


def submit(client, operation, *, acknowledge=False):
    result = post(
        client, operation, preview(client, operation), acknowledge=acknowledge
    )
    assert result.status_code == 200, result.json()
    return result.json()


def rejected(response, status, code):
    assert response.status_code == status, response.json()
    assert response.json()["error"]["code"] == code


def balance(client, location, product):
    response = client.get(
        API + "/balances", params={"location_id": location, "product_id": product}
    )
    assert response.status_code == 200, response.json()
    (row,) = response.json()
    return row


def test_preview_is_usable_in_another_api_process(client, scenario):
    login(client, scenario, Role.OWNER)
    operation = receipt(scenario.first, (scenario.sale, 1, "туба"))
    prepared = preview(client, operation)
    key = "receipt-across-processes"
    runner = """
import json
import sys
from fastapi.testclient import TestClient
from barberopt.auth.dependencies import SESSION_COOKIE
from barberopt.main import create_app

payload = json.load(sys.stdin)
with TestClient(create_app()) as api:
    api.cookies.set(SESSION_COOKIE, payload["session"])
    result = api.post(
        "/api/v1/inventory/operations",
        headers={"X-Barberopt-Request": "1"},
        json=payload["command"],
    )
    print(json.dumps({"status": result.status_code, "body": result.json()}))
"""
    completed = subprocess.run(
        [sys.executable, "-c", runner],
        input=json.dumps(
            {
                "session": client.cookies.get(SESSION_COOKIE),
                "command": {
                    "operation": operation,
                    "preview_token": prepared["preview_token"],
                    "key": key,
                },
            }
        ),
        env={**os.environ, "BARBEROPT_ENVIRONMENT": "local"},
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    posted = json.loads(completed.stdout)
    assert posted["status"] == 200, posted["body"]
    replay = post(client, operation, prepared, key=key)
    assert replay.status_code == 200
    assert replay.json()["id"] == posted["body"]["id"]
    rejected(post(client, operation, prepared), 409, "inventory_stale_preview")
    assert balance(client, scenario.closed, scenario.sale)["quantity"] == 1


def test_receipt_converts_units_atomically_and_requires_fresh_configuration(
    client, scenario, session_factory
):
    login(client, scenario, Role.OWNER)
    assert balance(client, scenario.closed, scenario.sale)["quantity"] is None
    data = receipt(
        scenario.first,
        (scenario.sale, 2, "коробка"),
        (scenario.sale, 1, "туба"),
        (scenario.work, 3, "пачка"),
    )
    prepared = preview(client, data)
    assert [row["quantity_after"] for row in prepared["movements"]] == [6, 7, 3]
    assert [row["receipt_factor"] for row in prepared["movements"]] == [3, 1, 1]
    forbidden_unit = receipt(
        scenario.first,
        (scenario.sale, 2, "коробка"),
        (scenario.work, 1, "штука"),
    )
    rejected(post(client, forbidden_unit, prepared), 422, "inventory_invalid_unit")
    assert balance(client, scenario.closed, scenario.sale)["quantity"] is None
    assert client.get(API + "/operations").json() == []
    with session_factory.begin() as session:
        lock_inventory(session, scenario.organization)
        session.get(InventoryProduct, scenario.sale).purchase_factor = 2
    rejected(post(client, data, prepared), 409, "inventory_stale_preview")
    result = submit(client, data)
    assert [row["quantity_after"] for row in result["movements"]] == [4, 5, 3]
    assert result["movements"][0]["receipt_input_unit"] == "коробка"
    assert result["movements"][0]["receipt_input_quantity"] == 2
    assert result["movements"][0]["receipt_factor"] == 2


def test_replacement_is_atomic_and_versions_change_with_zero_net_effect(
    client, scenario, session_factory
):
    login(client, scenario, Role.OWNER)
    submit(client, receipt(scenario.first, (scenario.sale, 4, "туба")))
    with session_factory.begin() as session:
        lock_inventory(session, scenario.organization)
        session.add(
            InventoryBranchSettings(
                organization_id=scenario.organization,
                branch_id=scenario.first,
                recent_restock_minutes=30,
            )
        )
    login(client, scenario, Role.MASTER)
    first = submit(client, location_operation("issue", scenario, scenario.chair))
    assert first["actor_employee_id"] == str(scenario.employee)
    login(client, scenario, Role.OWNER)
    stale_count = count(client, (scenario.chair, scenario.sale, 1))
    first_count = preview(client, stale_count)
    login(client, scenario, Role.MASTER)
    replace = location_operation("replace", scenario, scenario.chair)
    prepared = preview(client, replace)
    assert prepared["recent_restock"]["movement"]["operation_id"] == first["id"]
    rejected(post(client, replace, prepared), 409, "inventory_recent_restock")
    completed = post(client, replace, prepared, acknowledge=True)
    assert completed.status_code == 200
    assert [line["part"] for line in completed.json()["movements"]] == [
        "consume",
        "issue_out",
        "issue_in",
    ]
    assert balance(client, scenario.chair, scenario.sale)["quantity"] == 1
    assert balance(client, scenario.closed, scenario.sale)["quantity"] == 2
    relevant = client.get(
        API + "/last-movement",
        params={"product_id": scenario.sale, "location_id": scenario.chair},
    ).json()
    assert relevant["movement"]["operation_id"] == completed.json()["id"]
    assert relevant["movement"]["operation_kind"] == "replace"
    assert relevant["movement"]["actor_employee_id"] == str(scenario.employee)
    assert relevant["movement"]["actor_employee_name"] == "Демо Мастер"
    assert relevant["closed_quantity"] == 2
    assert relevant["in_use"]["known_quantity"] == 1
    login(client, scenario, Role.OWNER)
    rejected(post(client, stale_count, first_count), 409, "inventory_stale_preview")
    # Moving between work places is permitted to the owner.
    for source, target in (
        (scenario.chair, scenario.other_chair),
        (scenario.other_chair, scenario.common),
    ):
        move = {
            "kind": "move",
            "branch_id": str(scenario.first),
            "source_location_id": str(source),
            "destination_location_id": str(target),
            "product_id": str(scenario.sale),
            "quantity": 1,
        }
        submit(client, move)
    assert balance(client, scenario.closed, scenario.sale)["quantity"] == 2
    assert balance(client, scenario.chair, scenario.sale)["quantity"] == 0
    assert balance(client, scenario.common, scenario.sale)["quantity"] == 1
    login(client, scenario, Role.MASTER)
    submit(client, location_operation("finish", scenario, scenario.common))
    assert balance(client, scenario.common, scenario.sale)["quantity"] == 0
    assert balance(client, scenario.closed, scenario.sale)["quantity"] == 2


def test_attempt_to_replace_without_warehouse_stock_preserves_work_stock(
    client, scenario
):
    login(client, scenario, Role.OWNER)
    submit(client, receipt(scenario.first, (scenario.sale, 2, "туба")))
    login(client, scenario, Role.MASTER)
    submit(client, location_operation("issue", scenario, scenario.common))
    operation = location_operation("replace", scenario, scenario.common)
    prepared = preview(client, operation)
    submit(
        client,
        {
            "kind": "sale",
            "branch_id": str(scenario.first),
            "product_id": str(scenario.sale),
            "quantity": 1,
        },
    )
    rejected(post(client, operation, prepared), 409, "inventory_stale_preview")
    response = client.post(API + "/operations/preview", json=operation, headers=HEADERS)
    rejected(response, 409, "inventory_insufficient_stock")
    assert balance(client, scenario.common, scenario.sale)["quantity"] == 1
    assert balance(client, scenario.closed, scenario.sale)["quantity"] == 0
    assert {event["kind"] for event in client.get(API + "/operations").json()} == {
        "sale",
        "issue",
    }


def test_transfer_requires_scope_for_both_branches(client, scenario, session_factory):
    login(client, scenario, Role.OWNER)
    submit(client, receipt(scenario.first, (scenario.sale, 3, "туба")))
    data = {
        "kind": "transfer",
        "source_branch_id": str(scenario.first),
        "destination_branch_id": str(scenario.second),
        "product_id": str(scenario.sale),
        "quantity": 2,
    }
    cross_org = {**data, "destination_branch_id": str(scenario.foreign)}
    rejected(
        client.post(API + "/operations/preview", json=cross_org, headers=HEADERS),
        403,
        "branch_unavailable",
    )
    with session_factory.begin() as session:
        session.add(
            AccountBranch(
                organization_id=scenario.organization,
                account_id=scenario.admin,
                branch_id=scenario.second,
            )
        )
        session.add(
            InventoryAdminGrant(
                organization_id=scenario.organization,
                account_id=scenario.admin,
                branch_id=scenario.first,
                capability="transfer",
            )
        )
    login(client, scenario, Role.ADMIN)
    rejected(
        client.post(API + "/operations/preview", json=data, headers=HEADERS),
        403,
        "inventory_forbidden",
    )
    with session_factory.begin() as session:
        session.add(
            InventoryAdminGrant(
                organization_id=scenario.organization,
                account_id=scenario.admin,
                branch_id=scenario.second,
                capability="transfer",
            )
        )
    result = submit(client, data)
    assert result["actor_account_id"] == str(scenario.admin)
    assert [line["quantity_delta"] for line in result["movements"]] == [-2, 2]
    assert balance(client, scenario.closed, scenario.sale)["quantity"] == 1
    assert balance(client, scenario.other_closed, scenario.sale)["quantity"] == 2
    rows = client.get(
        API + "/balances/summary", params={"product_id": scenario.sale}
    ).json()
    assert rows[0]["closed"] == {
        "known_quantity": 3,
        "unknown_places": 0,
        "quantity": 3,
    }
    login(client, scenario, Role.MASTER)
    rejected(
        client.post(API + "/operations/preview", json=data, headers=HEADERS),
        403,
        "inventory_forbidden",
    )


def test_sales_have_server_actor_and_replay_before_staleness(client, scenario):
    login(client, scenario, Role.OWNER)
    submit(
        client,
        receipt(
            scenario.first, (scenario.sale, 2, "туба"), (scenario.work, 1, "пачка")
        ),
    )
    sale = {
        "kind": "sale",
        "branch_id": str(scenario.first),
        "product_id": str(scenario.sale),
        "quantity": 1,
    }
    login(client, scenario, Role.MASTER)
    spoofed = {**sale, "seller_employee_id": str(scenario.admin)}
    rejected(
        client.post(API + "/operations/preview", json=spoofed, headers=HEADERS),
        422,
        "invalid_request",
    )
    work = {**sale, "product_id": str(scenario.work)}
    rejected(
        client.post(API + "/operations/preview", json=work, headers=HEADERS),
        409,
        "inventory_wrong_purpose",
    )
    prepared = preview(client, sale)
    first = post(client, sale, prepared, key="physical-sale")
    assert first.status_code == 200
    sold = first.json()
    assert sold["seller_branch_id"] == str(scenario.first)
    assert sold["seller_employee_id"] == str(scenario.employee)
    assert sold["actor_account_id"] == str(scenario.master)
    assert sold["actor_employee_id"] == str(scenario.employee)
    assert post(client, sale, prepared, key="physical-sale").json()["id"] == sold["id"]
    rejected(
        post(client, {**sale, "quantity": 2}, prepared, key="physical-sale"),
        409,
        "inventory_idempotency_conflict",
    )
    assert balance(client, scenario.closed, scenario.sale)["quantity"] == 1
    events = client.get(
        API + "/sales", params={"seller_employee_id": str(scenario.employee)}
    ).json()
    assert [event["id"] for event in events] == [sold["id"]]
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    assert client.get(API + "/sales", params={"until": past}).json() == []
    rejected(
        client.get(API + "/sales", params={"seller_employee_id": str(uuid4())}),
        403,
        "inventory_forbidden",
    )
    login(client, scenario, Role.ADMIN)
    rejected(
        post(client, sale, prepared, key="physical-sale"),
        409,
        "inventory_idempotency_conflict",
    )


def test_count_rejects_movement_before_its_first_preview(client, scenario):
    login(client, scenario, Role.OWNER)
    submit(client, receipt(scenario.first, (scenario.sale, 5, "туба")))
    initial = balance(client, scenario.closed, scenario.sale)
    assert initial["quantity"] == 5 and initial["version"] == 1
    old_count = count(
        client,
        (scenario.common, scenario.sale, 0),
        (scenario.closed, scenario.sale, initial["quantity"]),
    )

    login(client, scenario, Role.MASTER)
    submit(
        client,
        {
            "kind": "sale",
            "branch_id": str(scenario.first),
            "product_id": str(scenario.sale),
            "quantity": 1,
        },
    )
    login(client, scenario, Role.OWNER)
    rejected(
        client.post(API + "/operations/preview", json=old_count, headers=HEADERS),
        409,
        "inventory_stale_preview",
    )
    assert balance(client, scenario.closed, scenario.sale)["quantity"] == 4
    untouched = balance(client, scenario.common, scenario.sale)
    assert untouched["quantity"] is None and untouched["version"] is None
    assert client.get(API + "/operations", params={"kind": "count"}).json() == []


def test_count_expected_version_distinguishes_absence_from_confirmed_zero(
    client, scenario
):
    login(client, scenario, Role.OWNER)
    initial = count(client, (scenario.common, scenario.sale, 0))
    (line,) = initial["lines"]
    assert line["expected_version"] is None
    absent = {name: value for name, value in line.items() if name != "expected_version"}
    invalid_lines = [
        absent,
        *({**line, "expected_version": value} for value in (0, -1, 1.0, True, "1")),
    ]
    for invalid in invalid_lines:
        rejected(
            client.post(
                API + "/operations/preview",
                json={**initial, "lines": [invalid]},
                headers=HEADERS,
            ),
            422,
            "invalid_request",
        )

    opening_count = submit(client, initial)
    assert opening_count["movements"][0]["quantity_before"] is None
    zero = balance(client, scenario.common, scenario.sale)
    assert zero["quantity"] == 0 and zero["version"] == 1
    rejected(
        client.post(API + "/operations/preview", json=initial, headers=HEADERS),
        409,
        "inventory_stale_preview",
    )

    current = count(client, (scenario.common, scenario.sale, 0))
    prepared = preview(client, current)
    assert prepared["movements"][0]["difference"] == 0
    key = "confirmed-zero-replay"
    posted = post(client, current, prepared, key=key)
    assert posted.status_code == 200
    repeated = post(client, current, prepared, key=key)
    assert repeated.status_code == 200
    assert repeated.json()["id"] == posted.json()["id"]
    latest = balance(client, scenario.common, scenario.sale)
    assert latest["quantity"] == 0 and latest["version"] == 2


def test_count_history_reconciliation_and_authorization(
    client, scenario, session_factory
):
    login(client, scenario, Role.OWNER)
    data = count(
        client,
        (scenario.closed, scenario.sale, 6),
        (scenario.common, scenario.sale, 0),
        (scenario.chair, scenario.sale, 2),
    )
    first = submit(client, data)
    assert [line["quantity_before"] for line in first["movements"]] == [None] * 3
    assert [line["difference"] for line in first["movements"]] == [None] * 3
    assert first["reason"] == data["reason"]
    next_count = count(
        client,
        (scenario.closed, scenario.sale, 4),
        (scenario.common, scenario.sale, 0),
        (scenario.chair, scenario.sale, 3),
    )
    confirmed = submit(client, next_count)
    assert [line["quantity_before"] for line in confirmed["movements"]] == [6, 0, 2]
    assert [line["difference"] for line in confirmed["movements"]] == [-2, 0, 1]
    assert [line["quantity_after"] for line in confirmed["movements"]] == [4, 0, 3]
    check = client.get(API + "/balances/reconciliation").json()
    assert check == {"consistent": True, "mismatches": []}
    params = {
        "branch_id": scenario.first,
        "product_id": scenario.sale,
        "category_id": scenario.category,
        "location_id": scenario.chair,
        "actor_account_id": scenario.owner,
        "kind": "count",
    }
    history = client.get(API + "/operations", params=params).json()
    assert [record["id"] for record in history] == [confirmed["id"], first["id"]]
    login(client, scenario, Role.ADMIN)
    rejected(
        client.post(API + "/operations/preview", json=data, headers=HEADERS),
        403,
        "inventory_forbidden",
    )
    # Detect a projection corruption directly inside the isolated test schema.
    with session_factory.begin() as session:
        row = session.get(
            InventoryBalance,
            (scenario.organization, scenario.first, scenario.common, scenario.sale),
        )
        session.delete(row)
    login(client, scenario, Role.OWNER)
    drift = client.get(API + "/balances/reconciliation").json()
    assert not drift["consistent"]
    assert len(drift["mismatches"]) == 1
    assert drift["mismatches"][0]["expected_quantity"] == 0
    assert drift["mismatches"][0]["projected_quantity"] is None


def test_recent_restock_and_replenishment_distinguish_unknown_from_zero(
    client, scenario, session_factory
):
    login(client, scenario, Role.OWNER)
    with session_factory.begin() as session:
        lock_inventory(session, scenario.organization)
        session.add_all(
            [
                InventoryStockPolicy(
                    organization_id=scenario.organization,
                    branch_id=scenario.first,
                    product_id=scenario.sale,
                    minimum_quantity=2,
                    target_quantity=5,
                ),
                InventoryStockPolicy(
                    organization_id=scenario.organization,
                    branch_id=scenario.first,
                    product_id=scenario.work,
                    minimum_quantity=1,
                    target_quantity=None,
                ),
                InventoryStockPolicy(
                    organization_id=scenario.organization,
                    branch_id=scenario.second,
                    product_id=scenario.sale,
                    minimum_quantity=None,
                    target_quantity=3,
                ),
                InventoryBranchSettings(
                    organization_id=scenario.organization,
                    branch_id=scenario.first,
                    recent_restock_minutes=30,
                ),
            ]
        )
        worker = Employee(
            organization_id=scenario.organization, name="Второй синтетический мастер"
        )
        session.add(worker)
        session.flush()
        session.add_all(
            [
                EmployeeBranch(
                    organization_id=scenario.organization,
                    branch_id=scenario.first,
                    employee_id=worker.id,
                ),
                Account(
                    organization_id=scenario.organization,
                    employee_id=worker.id,
                    email="another-inventory-master@barberopt.test",
                    role=Role.MASTER,
                    password_hash=password_hasher.hash(scenario.password),
                ),
            ]
        )
        owner = session.get(Account, scenario.owner)
        post_opening(
            session,
            owner,
            key="test-opening-seed",
            reason="синтетическая начальная сверка",
            amounts=[
                OpeningAmount(scenario.closed, scenario.sale, 2),
                OpeningAmount(scenario.other_closed, scenario.sale, 6),
            ],
        )
    rows = client.get(
        API + "/replenishment", params={"branch_id": scenario.first}
    ).json()
    assert len(rows) == 1 and rows[0]["status"] == "low"
    assert (
        rows[0]["suggested_purchase"] == 3
        and rows[0]["other_branches"][0]["quantity"] == 6
    )
    unknown = client.get(
        API + "/replenishment",
        params={"branch_id": scenario.first, "include_unknown": True},
    ).json()
    (missing,) = [item for item in unknown if item["status"] == "unknown"]
    assert (
        missing["balance"]["quantity"] is None and missing["suggested_purchase"] is None
    )
    login(client, scenario, Role.ADMIN)
    assert (
        client.get(API + "/replenishment", params={"branch_id": scenario.first}).json()[
            0
        ]["other_branches"]
        == []
    )
    login(client, scenario, Role.MASTER)
    issue = location_operation("issue", scenario, scenario.common)
    first = submit(client, issue)
    login(
        client, scenario, Role.MASTER, email="another-inventory-master@barberopt.test"
    )
    second_preview = preview(client, issue)
    assert second_preview["recent_restock"]["movement"]["operation_id"] == first["id"]
    rejected(post(client, issue, second_preview), 409, "inventory_recent_restock")
    completed = post(client, issue, second_preview, acknowledge=True)
    assert completed.status_code == 200
    assert completed.json()["actor_employee_id"] != str(scenario.employee)
    assert balance(client, scenario.common, scenario.sale)["quantity"] == 2
    finished = submit(client, location_operation("finish", scenario, scenario.common))
    last = client.get(
        API + "/last-movement",
        params={"product_id": scenario.sale, "location_id": scenario.common},
    ).json()
    assert last["movement"]["operation_id"] == finished["id"]
    assert last["last_restock"]["operation_id"] == completed.json()["id"]
    rows = client.get(
        API + "/replenishment", params={"branch_id": scenario.first}
    ).json()
    assert rows[0]["status"] == "out_of_stock" and rows[0]["suggested_purchase"] == 5


@pytest.mark.parametrize("same_key", [False, True])
def test_concurrent_issue_never_debits_twice(session_factory, scenario, same_key):
    with session_factory.begin() as session:
        post_opening(
            session,
            session.get(Account, scenario.owner),
            key="race-seed",
            amounts=[OpeningAmount(scenario.closed, scenario.sale, 1)],
            reason="синтетическая одна туба",
        )
    data = operation_type.validate_python(
        location_operation("issue", scenario, scenario.common)
    )
    with session_factory.begin() as session:
        prepared = preview_operation(
            session, session.get(Account, scenario.master), data
        )
    barrier = Barrier(2, timeout=8)

    def attempt(number):
        barrier.wait()
        try:
            with session_factory.begin() as session:
                actor = session.get(Account, scenario.master)
                command = PostOperation(
                    operation=data,
                    preview_token=prepared.preview_token,
                    key="same-race" if same_key else f"race-{number}",
                )
                return post_operation(session, actor, command).id, None
        except APIError as error:
            return None, error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(attempt, number) for number in range(2)]
        results = [future.result(timeout=15) for future in futures]
    assert len({key for key, _ in results if key is not None}) == 1
    if same_key:
        assert results[0] == results[1]
    else:
        assert [code for _, code in results if code is not None] == [
            "inventory_stale_preview"
        ]
    with session_factory() as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(InventoryOperation)
                .where(InventoryOperation.kind == "issue")
            )
            == 1
        )
        assert session.scalar(select(func.count()).select_from(InventoryMovement)) == 3
        assert (
            session.get(
                InventoryBalance,
                (scenario.organization, scenario.first, scenario.closed, scenario.sale),
            ).quantity
            == 0
        )
        assert (
            session.get(
                InventoryBalance,
                (scenario.organization, scenario.first, scenario.common, scenario.sale),
            ).quantity
            == 1
        )


def test_journal_filters_counterparty_lines_and_note_at_a_scope_boundary(
    client, scenario
):
    login(client, scenario, Role.OWNER)
    submit(client, receipt(scenario.first, (scenario.sale, 1, "туба")))
    transfer = submit(
        client,
        {
            "kind": "transfer",
            "source_branch_id": str(scenario.first),
            "destination_branch_id": str(scenario.second),
            "product_id": str(scenario.sale),
            "quantity": 1,
            "comment": "заметка о двух демонстрационных филиалах",
        },
    )
    login(client, scenario, Role.ADMIN)
    (visible,) = client.get(API + "/operations", params={"kind": "transfer"}).json()
    assert visible["id"] == transfer["id"]
    assert visible["comment"] is None
    assert {line["branch_id"] for line in visible["movements"]} == {str(scenario.first)}
    rejected(
        client.get(API + "/balances", params={"branch_id": scenario.second}),
        403,
        "branch_unavailable",
    )


def test_operation_validation_archived_items_and_openapi(
    client, scenario, session_factory
):
    login(client, scenario, Role.OWNER)
    for quantity in (0, -1, 1.0, 0.5, True, "1"):
        data = receipt(scenario.first, (scenario.sale, quantity, "туба"))
        rejected(
            client.post(API + "/operations/preview", json=data, headers=HEADERS),
            422,
            "invalid_request",
        )
    initial = submit(client, count(client, (scenario.closed, scenario.sale, 0)))
    with session_factory.begin() as session:
        lock_inventory(session, scenario.organization)
        session.get(InventoryProduct, scenario.sale).archived_at = datetime.now(UTC)
    operation = receipt(scenario.first, (scenario.sale, 1, "туба"))
    rejected(
        client.post(API + "/operations/preview", json=operation, headers=HEADERS),
        409,
        "inventory_product_archived",
    )
    history = client.get(
        API + "/operations", params={"product_id": scenario.sale}
    ).json()
    assert [entry["id"] for entry in history] == [initial["id"]]
    login(client, scenario, Role.ADMIN)
    operation = receipt(scenario.first, (scenario.work, 1, "пачка"))
    rejected(
        client.post(API + "/operations/preview", json=operation, headers=HEADERS),
        403,
        "inventory_forbidden",
    )
    definition = client.app.openapi()["paths"][API + "/operations/preview"]["post"]
    assert definition["responses"]["422"]["content"]["application/json"]["schema"][
        "$ref"
    ].endswith("/InventoryError")
    assert any(
        parameter["name"] == "X-Barberopt-Request"
        for parameter in definition["parameters"]
    )
