import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_inventory_operations import (
    API,
    HEADERS,
    login,
    post,
    preview,
    rejected,
    submit,
)
from test_inventory_operations import client as client  # noqa: PLC0414 (pytest fixture)
from test_inventory_operations import scenario as scenario  # noqa: PLC0414 (pytest fixture)

from barberopt.auth.models import Account, Role
from barberopt.bootstrap import DEMO_ACCOUNTS, bootstrap_demo
from barberopt.config import Settings
from barberopt.db import create_database_engine
from barberopt.errors import APIError
from barberopt.inventory.camouflage_stock import (
    plan_camouflage_consumption,
    post_camouflage_consumption,
)
from barberopt.inventory.configuration import ensure_default_locations
from barberopt.inventory.ledger import OpeningAmount, post_opening
from barberopt.inventory.models import (
    InventoryBranchSettings,
    InventoryCategory,
    InventoryOperation,
    InventoryProduct,
)
from barberopt.main import create_app
from barberopt.organizations.models import Branch

CAMOUFLAGE = API + "/camouflage"


@dataclass(frozen=True)
class Materials:
    american: UUID
    kondor: UUID
    developer: UUID
    legacy: UUID


@pytest.fixture
def materials(session_factory, scenario):
    with session_factory.begin() as session:

        def product(name, system, component, capacity, unit="туба", factor=1):
            return InventoryProduct(
                organization_id=scenario.organization,
                category_id=scenario.category,
                name=name,
                stock_unit=unit,
                purpose="both",
                purchase_factor=factor,
                purchase_unit="коробка" if factor > 1 else None,
                camouflage_system=system,
                camouflage_component=component,
                container_capacity_ml=capacity,
            )

        american = product(
            "синтетический American Crew", "american_crew", "dye", 40, factor=3
        )
        kondor = product("синтетический Kondor", "kondor", "dye", 60)
        developer = product(
            "синтетический оксид", "american_crew", "developer", 500, unit="флакон"
        )
        legacy = product("синтетическая прежняя туба", None, None, None)
        session.add_all((american, kondor, developer, legacy))
        session.flush()
        amounts = []
        for item in (american, kondor, developer, legacy):
            amounts.extend(
                (
                    OpeningAmount(scenario.closed, item.id, 5),
                    OpeningAmount(
                        scenario.common, item.id, int(item.id == legacy.id) * 2
                    ),
                )
            )
        amounts.append(OpeningAmount(scenario.chair, american.id, 0))
        owner = session.get(Account, scenario.owner)
        post_opening(
            session,
            owner,
            key="volume-fixture",
            amounts=amounts,
            reason="физический замер",
        )
        legacy.camouflage_system = "american_crew"
        legacy.camouflage_component = "dye"
        legacy.container_capacity_ml = 40
        return Materials(american.id, kondor.id, developer.id, legacy.id)


def send(client, path, body):
    return client.post(path, headers=HEADERS, json=body)


def volume(client, branch, product):
    response = client.get(
        CAMOUFLAGE + "/stock", params={"branch_id": branch, "product_id": product}
    )
    assert response.status_code == 200, response.json()
    (state,) = response.json()
    return state


def opening(branch, product, quantity=1):
    return {"branch_id": str(branch), "product_id": str(product), "quantity": quantity}


def preview_opening(client, request):
    response = send(client, CAMOUFLAGE + "/openings/preview", request)
    assert response.status_code == 200, response.json()
    preview = response.json()
    return {
        "opening": request,
        "key": str(uuid4()),
        "preview_token": preview["preview_token"],
    }, preview


def open_volume(client, branch, product):
    request, prepared = preview_opening(client, opening(branch, product))
    result = send(client, CAMOUFLAGE + "/openings", request)
    assert result.status_code == 200, result.json()
    return result.json(), prepared


def test_physical_open_adds_nominal_volume_and_replays(
    client, scenario, materials, session_factory
):
    login(client, scenario, Role.MASTER)
    branch, product = scenario.first, materials.american
    command, prepared = preview_opening(client, opening(branch, product))
    assert prepared["additional_ml"] == 40
    result = send(client, CAMOUFLAGE + "/openings", command)
    assert result.status_code == 200, result.json()
    recorded = result.json()
    assert [row["quantity_delta"] for row in recorded["operation"]["movements"]] == [
        -1,
        1,
    ]
    (event,) = recorded["volume_events"]
    assert event["remaining_before_ml"] is None
    assert event["delta_ml"] == event["capacity_ml"] == 40
    assert event["actor_account_id"] == str(scenario.master)
    assert send(client, CAMOUFLAGE + "/openings", command).json() == recorded
    rejected(
        send(client, CAMOUFLAGE + "/openings", {**command, "key": "other"}),
        409,
        "inventory_stale_preview",
    )
    assert open_volume(client, branch, materials.kondor)[1]["additional_ml"] == 60
    assert open_volume(client, branch, materials.developer)[1]["additional_ml"] == 500
    state = volume(client, branch, product)
    assert (
        state["closed_packages"],
        state["open_packages"],
        state["remaining_ml"],
    ) == (4, 1, 40)
    with session_factory.begin() as session:
        session.add(
            InventoryBranchSettings(
                organization_id=scenario.organization,
                branch_id=branch,
                recent_restock_minutes=15,
            )
        )
    command, prepared = preview_opening(client, opening(branch, product))
    assert (
        prepared["recent_restock"]["movement"]["operation_id"]
        == recorded["operation"]["id"]
    )
    rejected(
        send(client, CAMOUFLAGE + "/openings", command), 409, "inventory_recent_restock"
    )
    assert (
        send(
            client, CAMOUFLAGE + "/openings", {**command, "acknowledge_recent": True}
        ).status_code
        == 200
    )
    assert volume(client, branch, product)["remaining_ml"] == 80
    rejected(
        client.get(CAMOUFLAGE + "/stock", params={"branch_id": scenario.foreign}),
        403,
        "branch_unavailable",
    )


def test_report_correction_and_recovery_keep_measured_and_normative_history(
    client, scenario, materials, session_factory
):
    login(client, scenario, Role.MASTER)
    branch, dye, developer = scenario.first, materials.american, materials.developer
    opened, _ = open_volume(client, branch, dye)
    open_volume(client, branch, developer)
    identifier = opened["volume_events"][0]["package_id"]
    path = CAMOUFLAGE + "/packages/" + identifier
    report = {
        "expected_version": 1,
        "key": "early-empty",
        "reason": "визуальный осмотр",
    }
    result = send(client, path + "/report-empty", report)
    assert result.status_code == 200, result.json()
    (event,) = result.json()["volume_events"]
    assert (event["action"], event["delta_ml"], event["remaining_after_ml"]) == (
        "reported_empty",
        0,
        40,
    )
    assert send(client, path + "/report-empty", report).json() == result.json()
    pending = volume(client, branch, dye)
    assert (
        pending["open_packages"],
        pending["remaining_ml"],
        pending["available_ml"],
    ) == (1, 40, 0)
    correction = {**report, "key": "measured", "actual_remaining_ml": 25}
    rejected(send(client, path + "/correction", correction), 403, "inventory_forbidden")
    login(client, scenario, Role.OWNER)
    rejected(
        send(client, path + "/correction", correction), 409, "inventory_stale_preview"
    )
    corrected = send(
        client, path + "/correction", {**correction, "expected_version": 2}
    )
    assert corrected.status_code == 200, corrected.json()
    assert corrected.json()["volume_events"][0]["delta_ml"] == -15

    with session_factory.begin() as session:
        master = session.get(Account, scenario.master)
        plan = plan_camouflage_consumption(
            session,
            master,
            branch_id=branch,
            system="american_crew",
            dye_product_id=dye,
            developer_product_id=developer,
            dye_ml=25,
            developer_ml=25,
        )
        assert not plan.shortages
        post_camouflage_consumption(
            session,
            master,
            plan=plan,
            key="procedure:physical-observation",
            request_digest="a" * 64,
        )
    closed = client.get(path).json()
    assert closed["closed_at"] is not None and closed["remaining_ml"] == 0
    recovery = {
        "expected_version": closed["version"],
        "actual_remaining_ml": 8,
        "key": "found-material",
        "reason": "физически найдена та же упаковка",
    }
    rejected(
        send(client, path + "/correction", {**recovery, "actual_remaining_ml": 41}),
        422,
        "camouflage_capacity_exceeded",
    )
    result = send(client, path + "/correction", recovery)
    assert result.status_code == 200, result.json()
    restored = result.json()
    assert restored["operation"]["movements"][0]["quantity_delta"] == 1
    assert restored["volume_events"][0]["action"] == "correction"
    assert restored["volume_events"][0]["remaining_before_ml"] == 0
    assert restored["volume_events"][0]["remaining_after_ml"] == 8
    assert send(client, path + "/correction", recovery).json() == restored
    stock = volume(client, branch, dye)
    assert (
        stock["closed_packages"],
        stock["open_packages"],
        stock["available_ml"],
    ) == (4, 1, 8)
    filters = {"branch_id": branch, "package_id": identifier}
    rows = client.get(CAMOUFLAGE + "/history", params=filters).json()
    assert [row["action"] for row in rows] == [
        "correction",
        "procedure",
        "correction",
        "reported_empty",
        "open",
    ]
    assert sum(row["delta_ml"] for row in rows) == 8
    assert rows[0]["reason"] == recovery["reason"]
    login(client, scenario, Role.MASTER)
    own = client.get(CAMOUFLAGE + "/history", params=filters).json()
    assert [row["action"] for row in own] == ["procedure", "reported_empty", "open"]
    for forbidden in (
        "UPDATE inventory_camouflage_volume_events SET delta_ml = delta_ml",
        "DELETE FROM inventory_camouflage_volume_events",
        "TRUNCATE inventory_camouflage_volume_events",
    ):
        with pytest.raises(IntegrityError), session_factory.begin() as session:
            session.execute(text(forbidden))


def test_legacy_reconciliation_preserves_unknown_and_verified_zero(
    client, scenario, materials
):
    login(client, scenario, Role.OWNER)
    branch, product = scenario.first, materials.legacy
    prior = volume(client, branch, product)
    assert (
        prior["closed_packages"],
        prior["open_packages"],
        prior["remaining_ml"],
    ) == (5, 2, None)
    assert not prior["volume_verified"] and not prior["packages"]
    result = send(client, CAMOUFLAGE + "/openings/preview", opening(branch, product))
    rejected(result, 409, "camouflage_stock_shortage")
    (shortage,) = result.json()["error"]["details"]["shortages"]
    assert (
        shortage["code"],
        shortage["available_ml"],
        shortage["closed_packages"],
    ) == ("needs_reconciliation", None, 5)
    command = {
        "branch_id": str(branch),
        "product_id": str(product),
        "key": "legacy-check",
        "expected_version": prior["work_version"],
        "measured_remaining_ml": [10, 22],
        "reason": "измерены две физические тубы",
    }
    path = CAMOUFLAGE + "/legacy-reconciliation"
    rejected(
        send(client, path, {**command, "expected_version": None}),
        409,
        "inventory_stale_preview",
    )
    rejected(
        send(client, path, {**command, "measured_remaining_ml": [10, 41]}),
        422,
        "camouflage_capacity_exceeded",
    )
    result = send(client, path, command)
    assert result.status_code == 200, result.json()
    assert result.json()["operation"]["movements"][0]["quantity_delta"] == 0
    assert [row["action"] for row in result.json()["volume_events"]] == [
        "legacy_reconcile"
    ] * 2
    state = volume(client, branch, product)
    assert state["volume_verified"]
    assert (
        state["open_packages"],
        state["closed_packages"],
        state["remaining_ml"],
    ) == (2, 5, 32)

    unknown = volume(client, scenario.second, product)
    assert (
        unknown["open_packages"],
        unknown["work_version"],
        unknown["remaining_ml"],
    ) == (None, None, None)
    zero = {
        **command,
        "branch_id": str(scenario.second),
        "key": "confirmed-zero",
        "measured_remaining_ml": [],
        "reason": "общая зона осмотрена и пуста",
    }
    del zero["expected_version"]
    rejected(send(client, path, zero), 422, "invalid_request")
    result = send(client, path, {**zero, "expected_version": None})
    assert result.status_code == 200, result.json()
    assert result.json()["volume_events"] == []
    state = volume(client, scenario.second, product)
    assert (state["open_packages"], state["remaining_ml"], state["work_version"]) == (
        0,
        0,
        1,
    )
    assert state["volume_verified"] and state["closed_packages"] is None


def test_generic_ledger_cannot_separate_work_count_from_volume(
    client, scenario, materials, session_factory
):
    login(client, scenario, Role.OWNER)
    branch, product = scenario.first, materials.american
    location = {"location_id": str(scenario.common), "product_id": str(product)}
    operation = {"branch_id": str(branch), "quantity": 1, **location}
    preview_path = API + "/operations/preview"
    for kind in ("issue", "replace", "finish"):
        rejected(
            send(client, preview_path, {"kind": kind, **operation}),
            409,
            "camouflage_volume_required",
        )
    move = {
        "kind": "move",
        "branch_id": str(branch),
        "quantity": 1,
        "source_location_id": str(scenario.common),
        "destination_location_id": str(scenario.chair),
        "product_id": str(product),
    }
    rejected(send(client, preview_path, move), 409, "camouflage_volume_required")
    count = {
        "kind": "count",
        "reason": "физический подсчёт",
        "lines": [{**location, "actual_quantity": 1, "expected_version": 1}],
    }
    rejected(send(client, preview_path, count), 409, "camouflage_volume_required")
    receipt = {
        "kind": "receipt",
        "branch_id": str(branch),
        "lines": [{"product_id": str(product), "quantity": 1, "unit": "коробка"}],
    }
    assert submit(client, receipt)["movements"][0]["quantity_delta"] == 3
    transfer = {
        "kind": "transfer",
        "source_branch_id": str(branch),
        "destination_branch_id": str(scenario.second),
        "product_id": str(product),
        "quantity": 2,
    }
    assert [row["quantity_delta"] for row in submit(client, transfer)["movements"]] == [
        -2,
        2,
    ]
    state = volume(client, branch, product)
    assert (
        state["closed_packages"],
        state["open_packages"],
        state["remaining_ml"],
    ) == (6, 0, 0)
    rejected(
        send(client, API + f"/products/{product}/archive", {}), 409, "product_has_stock"
    )
    rejected(
        send(
            client, API + f"/branches/{branch}/locations/{scenario.common}/archive", {}
        ),
        409,
        "default_location_required",
    )
    with pytest.raises(APIError) as caught, session_factory.begin() as session:
        owner = session.get(Account, scenario.owner)
        post_opening(
            session,
            owner,
            key="forbidden-work",
            reason="физический подсчёт",
            amounts=[OpeningAmount(scenario.chair, materials.kondor, 1)],
        )
    assert caught.value.code == "camouflage_volume_required"


@pytest.mark.parametrize("same_key", [False, True])
def test_concurrent_physical_opening_preserves_projection(
    postgres_url, client, scenario, materials, same_key
):
    login(client, scenario, Role.MASTER)
    branch, product = scenario.first, materials.american
    command, _ = preview_opening(client, opening(branch, product, 5))
    barrier = Barrier(2)

    def try_post(key):
        with TestClient(
            create_app(Settings(database_url=postgres_url, environment="local"))
        ) as worker:
            login(worker, scenario, Role.MASTER)
            barrier.wait(timeout=10)
            response = send(worker, CAMOUFLAGE + "/openings", {**command, "key": key})
            return response.status_code, response.json()

    keys = ("parallel-one", "parallel-one" if same_key else "parallel-two")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(try_post, keys))
    good = [data for status, data in results if status == 200]
    if same_key:
        assert len(good) == 2 and good[0] == good[1]
    else:
        assert len(good) == 1
        assert [data["error"]["code"] for status, data in results if status == 409] == [
            "inventory_stale_preview"
        ]
    state = volume(client, branch, product)
    assert (
        state["closed_packages"],
        state["open_packages"],
        state["remaining_ml"],
    ) == (0, 5, 200)


def test_sale_price_snapshots_and_legacy_idempotency(
    client, scenario, materials, session_factory
):
    login(client, scenario, Role.MASTER)
    branch, product = scenario.first, materials.american
    sale = {
        "kind": "sale",
        "branch_id": str(branch),
        "product_id": str(product),
        "quantity": 1,
    }
    before = preview(client, sale)
    assert before["suggested_unit_price_kopecks"] is None
    existing = post(client, sale, before, key="legacy-sale")
    assert existing.status_code == 200, existing.json()
    assert existing.json()["actual_sale_total_kopecks"] is None
    old_payload = json.dumps(
        {**sale, "comment": None},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )

    def set_price(amount):
        with session_factory.begin() as session:
            item = session.get(InventoryProduct, product)
            item.retail_price_kopecks = amount
            item.retail_price_updated_at = datetime.now(UTC)

    with session_factory.begin() as session:
        stored = session.get(InventoryOperation, UUID(existing.json()["id"]))
        assert stored.request_digest == sha256(old_payload.encode()).hexdigest()

    set_price(158_500)
    replayed = post(
        client, {**sale, "actual_sale_total_kopecks": None}, before, key="legacy-sale"
    )
    assert replayed.json() == existing.json()
    for invalid in ("200", 4.5, True, -50):
        rejected(
            send(
                client,
                API + "/operations/preview",
                {**sale, "actual_sale_total_kopecks": invalid},
            ),
            422,
            "invalid_request",
        )
    charged = {**sale, "actual_sale_total_kopecks": 0}
    prepared = preview(client, charged)
    assert prepared["suggested_unit_price_kopecks"] == 158_500
    set_price(162_000)
    rejected(
        post(client, charged, prepared, key="priced-sale"),
        409,
        "inventory_stale_preview",
    )
    fresh = preview(client, charged)
    assert fresh["suggested_unit_price_kopecks"] == 162_000
    result = post(client, charged, fresh, key="priced-sale")
    assert result.status_code == 200, result.json()
    snapshot = result.json()
    assert snapshot["actual_sale_total_kopecks"] == 0
    assert snapshot["suggested_unit_price_kopecks"] == 162_000
    set_price(189_000)
    assert post(client, charged, fresh, key="priced-sale").json() == snapshot
    rejected(
        post(client, sale, fresh, key="priced-sale"),
        409,
        "inventory_idempotency_conflict",
    )
    stock = volume(client, branch, product)
    assert (stock["closed_packages"], stock["remaining_ml"]) == (3, 0)


def test_upgrade_preserves_0007_sale_and_physical_counts(
    bare_postgres_url, monkeypatch
):
    monkeypatch.setenv("BARBEROPT_DATABASE_URL", bare_postgres_url)
    migration = Config(Path(__file__).resolve().parents[1] / "alembic.ini")
    command.upgrade(migration, "0007_inventory")
    engine = create_database_engine(bare_postgres_url)
    product_id, operation_id = uuid4(), uuid4()
    password = token_urlsafe(24)
    try:
        with Session(engine) as session, session.begin():
            org = bootstrap_demo(session, password)
            branch = session.scalar(
                select(Branch).where(
                    Branch.organization_id == org.id, Branch.code == "demo-1"
                )
            )
            master = session.scalar(
                select(Account).where(
                    Account.organization_id == org.id, Account.role == Role.MASTER
                )
            )
            category = InventoryCategory(
                organization_id=org.id, name="старый ассортимент"
            )
            session.add(category)
            session.flush()
            closed, common = ensure_default_locations(
                session, organization_id=org.id, branch_id=branch.id
            )
            closed_id, common_id = closed.id, common.id
            payload = json.dumps(
                {
                    "kind": "sale",
                    "branch_id": str(branch.id),
                    "product_id": str(product_id),
                    "quantity": 1,
                    "comment": None,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            params = {
                "product": product_id,
                "org": org.id,
                "category": category.id,
                "branch": branch.id,
                "common": common_id,
                "closed": closed_id,
                "actor": master.id,
                "employee": master.employee_id,
                "operation": operation_id,
                "digest": sha256(payload.encode()).hexdigest(),
            }
            session.execute(
                text("""
                INSERT INTO inventory_products
                    (id, organization_id, category_id, name, normalized_name, stock_unit, purpose)
                VALUES (:product, :org, :category, 'старый товар', 'старый товар', 'туба', 'both')
            """),
                params,
            )
            session.execute(
                text("""
                INSERT INTO inventory_operations
                    (id, organization_id, kind, actor_account_id, actor_employee_id,
                     seller_employee_id, seller_branch_id, idempotency_key, request_digest)
                VALUES (:operation, :org, 'sale', :actor, :employee, :employee,
                        :branch, 'legacy-db-sale', :digest)
            """),
                params,
            )
            session.execute(
                text("""
                INSERT INTO inventory_movements
                    (operation_id, position, organization_id, branch_id, location_id, product_id,
                     quantity_delta, part, quantity_before, quantity_after)
                VALUES (:operation, 1, :org, :branch, :closed, :product, -1, 'sale', 5, 4)
            """),
                params,
            )
            session.execute(
                text("""
                INSERT INTO inventory_balances
                    (organization_id, branch_id, location_id, product_id, quantity, version)
                VALUES (:org, :branch, :closed, :product, 4, 2),
                       (:org, :branch, :common, :product, 2, 1)
            """),
                params,
            )

        command.upgrade(migration, "head")
        with engine.connect() as connection:
            current = connection.execute(
                text("""
                SELECT location_id, quantity, version FROM inventory_balances WHERE product_id = :product
            """),
                {"product": product_id},
            )
            assert {
                row.location_id: (row.quantity, row.version) for row in current
            } == {
                closed_id: (4, 2),
                common_id: (2, 1),
            }
            assert (
                connection.scalar(
                    text("SELECT count(*) FROM inventory_camouflage_packages")
                )
                == 0
            )
            assert (
                connection.scalar(
                    text("SELECT count(*) FROM inventory_camouflage_volume_events")
                )
                == 0
            )
            assert connection.execute(
                text("""
                SELECT camouflage_system, retail_price_kopecks FROM inventory_products WHERE id = :product
            """),
                {"product": product_id},
            ).one() == (None, None)
    finally:
        engine.dispose()

    settings = Settings(database_url=bare_postgres_url, environment="local")
    with TestClient(create_app(settings)) as client:
        authenticated = send(
            client,
            "/api/v1/auth/login",
            {"email": DEMO_ACCOUNTS[Role.MASTER], "password": password},
        )
        assert authenticated.status_code == 200
        sale = json.loads(payload)
        for previous in (sale, {**sale, "actual_sale_total_kopecks": None}):
            replay = post(
                client, previous, {"preview_token": "0" * 64}, key="legacy-db-sale"
            )
            assert replay.status_code == 200, replay.json()
            result = replay.json()
            assert result["id"] == str(operation_id)
            assert result["suggested_unit_price_kopecks"] is None
            assert result["actual_sale_total_kopecks"] is None
            assert result["movements"][0]["quantity_after"] == 4
