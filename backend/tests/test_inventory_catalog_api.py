from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from conftest import ALEMBIC_INI
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from barberopt.auth.models import Account, AccountBranch, Role
from barberopt.bootstrap import DEMO_ACCOUNTS, bootstrap_demo
from barberopt.config import Settings
from barberopt.db import create_database_engine
from barberopt.errors import APIError
from barberopt.inventory.access import require_branch
from barberopt.inventory.ledger import OpeningAmount, post_opening
from barberopt.inventory.models import (
    InventoryAdminGrant,
    InventoryBalance,
    InventoryLocation,
    InventoryMovement,
    InventoryOperation,
)
from barberopt.main import create_app
from barberopt.organizations.models import Branch, Organization

API = "/api/v1/inventory"
MUTATION = {"X-Barberopt-Request": "1"}


@dataclass(frozen=True)
class Scenario:
    password: str = field(repr=False)
    org_id: UUID
    first: UUID
    second: UUID
    outside: UUID
    owner_id: UUID
    admin_id: UUID
    employee_id: UUID


@pytest.fixture
def scenario(session_factory: sessionmaker[Session]) -> Scenario:
    password = token_urlsafe(27)
    with session_factory.begin() as session:
        organization = bootstrap_demo(session, password)
        first, second = session.scalars(
            select(Branch)
            .where(Branch.organization_id == organization.id)
            .order_by(Branch.code)
        ).all()
        accounts = {
            account.role: account
            for account in session.scalars(
                select(Account).where(Account.organization_id == organization.id)
            )
        }
        outside = Organization(
            slug="catalog-test-other", name="другая тестовая организация"
        )
        session.add(outside)
        session.flush()
        outside_branch = Branch(
            organization_id=outside.id, name="внешний филиал", code="other"
        )
        session.add(outside_branch)
        session.flush()
        return Scenario(
            password,
            organization.id,
            first.id,
            second.id,
            outside_branch.id,
            accounts[Role.OWNER].id,
            accounts[Role.ADMIN].id,
            accounts[Role.MASTER].employee_id,
        )


@pytest.fixture
def client(postgres_url: str):
    with TestClient(
        create_app(Settings(database_url=postgres_url, environment="local")),
        headers=MUTATION,
    ) as application:
        yield application


def login(client: TestClient, scenario: Scenario, role: Role) -> None:
    client.cookies.clear()
    result = client.post(
        "/api/v1/auth/login",
        json={"email": DEMO_ACCOUNTS[role], "password": scenario.password},
    )
    assert result.status_code == 200


def add_category(client: TestClient) -> str:
    response = client.post(f"{API}/categories", json={"name": "Учебная косметика"})
    assert response.status_code == 201
    return response.json()["id"]


def sample(category_id: str, **fields) -> dict:
    return {
        "category_id": category_id,
        "name": "Помада учебная",
        "brand": "Morgan’s",
        "packaging": "50 г",
        "variant": "нейтральная",
        "stock_unit": "банка",
        "purpose": "both",
        **fields,
    }


def add_product(client: TestClient, body: dict) -> str:
    response = client.post(f"{API}/products", json=body)
    assert response.status_code == 201
    return response.json()["id"]


def test_price_and_camouflage_fields_use_existing_catalog_authorization(
    client, scenario
):
    login(client, scenario, Role.OWNER)
    category_id = add_category(client)
    tagged = {
        "camouflage_system": "american_crew",
        "camouflage_component": "dye",
        "container_capacity_ml": 40,
    }
    special = sample(category_id, **tagged, retail_price_kopecks=0)

    login(client, scenario, Role.ADMIN)
    assert client.post(f"{API}/products", json=special).status_code == 403
    unpriced = add_product(client, sample(category_id, name="Обычный учебный товар"))
    assert (
        client.get(f"{API}/products/{unpriced}").json()["retail_price_kopecks"] is None
    )

    login(client, scenario, Role.OWNER)
    for fields in (
        {"retail_price_kopecks": 1.25},
        {"retail_price_kopecks": -1},
        {"camouflage_system": "american_crew"},
        {"attributes": {"catalog_import_source": "synthetic"}},
        {"retail_price_import_source": "synthetic"},
    ):
        assert (
            client.post(
                f"{API}/products", json=sample(category_id, **fields)
            ).status_code
            == 422
        )
    saved = client.post(f"{API}/products", json=special)
    assert saved.status_code == 201
    item = saved.json()
    assert item["retail_price_kopecks"] == 0
    assert item["retail_price_updated_at"] is not None
    assert item["retail_price_import_source"] is None
    identifier = item["id"]

    legacy_put = client.put(f"{API}/products/{identifier}", json=sample(category_id))
    assert legacy_put.status_code == 200
    current = legacy_put.json()
    assert {key: current[key] for key in tagged} == tagged
    assert current["retail_price_kopecks"] == 0
    assert current["retail_price_updated_at"] == item["retail_price_updated_at"]
    cleared = client.put(
        f"{API}/products/{identifier}",
        json=sample(category_id, retail_price_kopecks=None),
    )
    assert cleared.status_code == 200
    assert cleared.json()["retail_price_kopecks"] is None
    assert cleared.json()["retail_price_updated_at"] != item["retail_price_updated_at"]


def test_product_camouflage_activation_preserves_history_and_protects_chairs(
    client, scenario, session_factory
):
    login(client, scenario, Role.OWNER)
    category_id = add_category(client)
    eligible = sample(category_id, name="Прежний товар на складе", stock_unit="туба")
    in_chair = sample(category_id, name="Прежний товар в кресле", stock_unit="туба")
    eligible_id = add_product(client, eligible)
    chair_product_id = add_product(client, in_chair)
    branch_locations = defaults(client, scenario.first)
    chair = client.post(
        f"{API}/branches/{scenario.first}/locations",
        json={"name": "Учебное кресло", "kind": "chair"},
    )
    assert chair.status_code == 201
    with session_factory.begin() as session:
        owner = session.get(Account, scenario.owner_id)
        amounts = [
            OpeningAmount(
                location_id=UUID(branch_locations["closed"]),
                product_id=UUID(eligible_id),
                quantity=5,
            ),
            OpeningAmount(
                location_id=UUID(branch_locations["common"]),
                product_id=UUID(eligible_id),
                quantity=1,
            ),
            OpeningAmount(
                location_id=UUID(chair.json()["id"]),
                product_id=UUID(chair_product_id),
                quantity=1,
            ),
        ]
        post_opening(
            session,
            owner,
            key="catalog-before-volume",
            amounts=amounts,
            reason="Учебный остаток",
        )
    tagged = {
        "camouflage_system": "american_crew",
        "camouflage_component": "dye",
        "container_capacity_ml": 40,
    }
    locked_chair = client.put(
        f"{API}/products/{chair_product_id}", json={**in_chair, **tagged}
    )
    assert locked_chair.status_code == 409
    assert locked_chair.json()["error"]["code"] == "camouflage_stock_at_chair"
    activated = client.put(f"{API}/products/{eligible_id}", json={**eligible, **tagged})
    assert activated.status_code == 200
    assert activated.json()["container_capacity_ml"] == 40
    changed = client.put(
        f"{API}/products/{eligible_id}",
        json={**eligible, **tagged, "container_capacity_ml": 60},
    )
    assert changed.status_code == 409
    assert changed.json()["error"]["code"] == "camouflage_product_locked"
    with session_factory() as session:
        assert sorted(session.scalars(select(InventoryBalance.quantity))) == [1, 1, 5]
        assert session.scalar(select(func.count()).select_from(InventoryMovement)) == 3


def defaults(client: TestClient, branch_id: UUID) -> dict:
    response = client.put(f"{API}/branches/{branch_id}/locations/defaults")
    assert response.status_code == 200
    return {location["kind"]: location["id"] for location in response.json()}


def test_archive_waits_for_camouflage_reconciliation(client, scenario, session_factory):
    login(client, scenario, Role.OWNER)
    category_id = add_category(client)
    dye, developer = (
        add_product(
            client,
            sample(
                category_id,
                name=f"Учебный компонент {component}",
                stock_unit=unit,
                camouflage_system="american_crew",
                camouflage_component=component,
                container_capacity_ml=15,
            ),
        )
        for component, unit in (("dye", "туба"), ("developer", "флакон"))
    )
    unrelated = add_product(client, sample(category_id))
    locations = defaults(client, scenario.first)
    with session_factory.begin() as session:
        post_opening(
            session,
            session.get_one(Account, scenario.owner_id),
            key="archive-test-confirmed-zero",
            amounts=[
                OpeningAmount(
                    location_id=UUID(locations["common"]),
                    product_id=UUID(dye),
                    quantity=0,
                )
            ],
            reason="Учебный подтверждённый ноль",
        )

    login(client, scenario, Role.MASTER)
    procedures = f"{API}/camouflage/procedures"
    procedure = {
        "occurrence_id": str(uuid4()),
        "branch_id": str(scenario.first),
        "occurred_at": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        "procedure_kind": "beard",
        "system": "american_crew",
        "dye_product_id": dye,
        "developer_product_id": developer,
        "service_price_kopecks": None,
    }
    preview = client.post(f"{procedures}/preview", json=procedure)
    assert preview.status_code == 200
    assert not preview.json()["can_post"]
    response = client.post(
        f"{procedures}/confirm",
        json={
            "procedure": procedure,
            "preview_token": preview.json()["preview_token"],
            "actually_performed": True,
        },
    )
    assert response.status_code == 200
    waiting = response.json()
    assert waiting["status"] == "reconciliation_required" and waiting["posting"] is None

    login(client, scenario, Role.OWNER)
    for product in (dye, developer):
        blocked = client.post(f"{API}/products/{product}/archive")
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "product_has_pending_camouflage"
        assert client.get(f"{API}/products/{product}").json()["archived_at"] is None
    assert client.post(f"{API}/products/{unrelated}/archive").status_code == 200

    with session_factory.begin() as session:
        post_opening(
            session,
            session.get_one(Account, scenario.owner_id),
            key="archive-test-stock-found",
            amounts=[
                OpeningAmount(
                    location_id=UUID(locations[kind]),
                    product_id=UUID(product),
                    quantity=quantity,
                )
                for kind, product, quantity in (
                    ("closed", dye, 1),
                    ("closed", developer, 1),
                    ("common", developer, 0),
                )
            ],
            reason="Учебный остаток после сверки",
        )
    reconciliation = f"{procedures}/{waiting['id']}/reconciliation"
    opening = {"dye_packages": 1, "developer_packages": 1}
    ready = client.post(f"{reconciliation}/preview", json=opening)
    assert ready.status_code == 200 and ready.json()["can_post"]
    posted = client.post(
        reconciliation,
        json={
            "opening": opening,
            "physical_receipt_confirmed": True,
            "preview_token": ready.json()["preview_token"],
            "reason": "Учебная складская сверка",
        },
    )
    assert posted.status_code == 200 and posted.json()["status"] == "posted"
    for product in (dye, developer):
        archived = client.post(f"{API}/products/{product}/archive")
        assert archived.status_code == 200
        assert archived.json()["archived_at"] is not None


def test_catalog_variants_confirmation_and_admin_create(
    client: TestClient, scenario: Scenario, session_factory: sessionmaker[Session]
):
    login(client, scenario, Role.OWNER)
    category_id = add_category(client)
    repeated = client.post(f"{API}/categories", json={"name": "УЧЕБНАЯ   КОСМЕТИКА"})
    assert repeated.json()["error"]["code"] == "category_name_conflict"

    login(client, scenario, Role.ADMIN)
    assert (
        client.post(f"{API}/categories", json={"name": "Недоступно"}).status_code == 403
    )
    assert client.get(f"{API}/categories").json()[0]["id"] == category_id
    first = add_product(
        client, sample(category_id, manufacturer_sku="SAMPLE-50", barcode="001234")
    )
    second = add_product(client, sample(category_id, packaging="100 г"))
    third = add_product(client, sample(category_id, variant="тёмная", purpose="work"))
    assert len({first, second, third}) == 3

    duplicate = sample(
        category_id, name="ПОМАДА  УЧЕБНАЯ", brand="morgan's", barcode="001234"
    )
    preview = client.post(f"{API}/products/duplicate-preview", json=duplicate)
    assert preview.status_code == 200
    evidence = preview.json()
    assert evidence["total"] == 1
    assert evidence["candidates"][0]["id"] == first
    assert set(evidence["candidates"][0]["reasons"]) == {"name", "barcode"}
    rejected = client.post(f"{API}/products", json=duplicate)
    assert rejected.status_code == 409
    assert rejected.json()["error"]["details"] == evidence
    confirmed = {**duplicate, "duplicate_confirmation": evidence["confirmation"]}
    separate = add_product(client, confirmed)
    assert separate != first
    assert client.post(f"{API}/products", json=confirmed).status_code == 409
    assert client.put(f"{API}/products/{first}", json=duplicate).status_code == 403

    page = client.get(
        f"{API}/products",
        params={
            "q": "MORGAN'S",
            "category_id": category_id,
            "sort": "-created",
            "purpose": "sale",
            "limit": 1,
            "offset": 1,
        },
    ).json()
    assert page["total"] == 3 and len(page["items"]) == 1
    assert (
        client.get(f"{API}/products", params={"q": "sample-50"}).json()["items"][0][
            "id"
        ]
        == first
    )
    assert client.get(f"{API}/products", params={"q": "001234"}).json()["total"] == 2
    assert client.get(f"{API}/products", params={"q": "%"}).json()["total"] == 0
    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(InventoryBalance)) == 0

    login(client, scenario, Role.MASTER)
    assert client.get(f"{API}/products").json()["total"] == 4
    assert client.post(f"{API}/products", json=sample(category_id)).status_code == 403
    assert client.get(f"{API}/products/{uuid4()}").status_code == 404
    login(client, scenario, Role.OWNER)
    edited = client.put(
        f"{API}/products/{separate}",
        json={**duplicate, "description": "обновлённая карточка"},
    )
    assert edited.status_code == 200 and edited.json()["id"] == separate


def test_settings_chairs_permissions_and_revocation(
    client: TestClient, scenario: Scenario, session_factory: sessionmaker[Session]
):
    login(client, scenario, Role.OWNER)
    category_id = add_category(client)
    product = add_product(client, sample(category_id))
    one = f"{API}/branches/{scenario.first}"
    two = f"{API}/branches/{scenario.second}"
    assert client.get(f"{API}/branches/{scenario.outside}/locations").status_code == 403
    assert client.get(f"{one}/settings").json()["recent_restock_minutes"] is None
    assert (
        client.put(f"{one}/settings", json={"recent_restock_minutes": 30}).json()[
            "recent_restock_minutes"
        ]
        == 30
    )
    assert client.get(f"{two}/settings").json()["recent_restock_minutes"] is None
    assert (
        client.put(f"{one}/settings", json={"recent_restock_minutes": 1.5}).status_code
        == 422
    )
    levels = f"stock-policies/{product}"
    assert (
        client.put(
            f"{one}/{levels}", json={"minimum_quantity": 5, "target_quantity": 2}
        ).status_code
        == 200
    )
    assert (
        client.put(f"{two}/{levels}", json={"target_quantity": 4}).json()[
            "minimum_quantity"
        ]
        is None
    )
    assert client.get(f"{one}/{levels}").json()["target_quantity"] == 2

    default = defaults(client, scenario.first)
    assert defaults(client, scenario.first) == default
    repeated = client.post(
        f"{one}/locations", json={"kind": "closed", "name": "Другой"}
    )
    assert repeated.json()["error"]["code"] == "default_location_exists"
    first_chair = client.post(f"{one}/locations", json={"name": "Кресло A"}).json()[
        "id"
    ]
    second_chair = client.post(f"{two}/locations", json={"name": "Кресло A"}).json()[
        "id"
    ]
    first_preference = f"{one}/employees/{scenario.employee_id}/chair-preference"
    second_preference = f"{two}/employees/{scenario.employee_id}/chair-preference"
    assert (
        client.put(first_preference, json={"location_id": second_chair}).status_code
        == 404
    )
    assert (
        client.put(
            first_preference, json={"location_id": default["common"]}
        ).status_code
        == 409
    )
    assert (
        client.put(first_preference, json={"location_id": first_chair}).status_code
        == 200
    )
    assert (
        client.put(second_preference, json={"location_id": second_chair}).status_code
        == 200
    )
    assert client.post(f"{one}/locations/{first_chair}/archive").status_code == 200
    assert client.get(first_preference).json()["location_id"] is None
    assert client.get(second_preference).json()["location_id"] == second_chair

    grant = f"{one}/admin-grants/{scenario.admin_id}"
    with session_factory() as session:
        admin = session.get_one(Account, scenario.admin_id)
        with pytest.raises(APIError, match="inventory_forbidden"):
            require_branch(session, admin, scenario.first, action="receipt")
    assert client.put(grant, json={"capabilities": ["receipt"]}).json()[
        "capabilities"
    ] == ["receipt"]
    assert (
        client.put(
            f"{two}/admin-grants/{scenario.admin_id}", json={"capabilities": ["count"]}
        ).status_code
        == 404
    )
    with session_factory() as session:
        admin = session.get_one(Account, scenario.admin_id)
        assert (
            require_branch(session, admin, scenario.first, action="receipt").id
            == scenario.first
        )
        with pytest.raises(APIError, match="inventory_forbidden"):
            require_branch(session, admin, scenario.first, action="count")
    assert client.put(grant, json={"capabilities": []}).json()["capabilities"] == []

    login(client, scenario, Role.ADMIN)
    assert client.get(f"{one}/locations").status_code == 200
    assert client.get(f"{two}/locations").status_code == 403
    assert client.put(grant, json={"capabilities": ["receipt"]}).status_code == 403
    login(client, scenario, Role.MASTER)
    assert client.get(second_preference).status_code == 200
    assert client.get(f"{two}/employees/{uuid4()}/chair-preference").status_code == 403

    login(client, scenario, Role.OWNER)
    assert client.put(grant, json={"capabilities": ["receipt"]}).status_code == 200
    with session_factory.begin() as session:
        membership = session.get_one(
            AccountBranch, (scenario.org_id, scenario.admin_id, scenario.first)
        )
        session.delete(membership)
    with session_factory() as session:
        assert (
            session.scalar(select(func.count()).select_from(InventoryAdminGrant)) == 0
        )
        with pytest.raises(APIError, match="branch_unavailable"):
            require_branch(
                session,
                session.get_one(Account, scenario.admin_id),
                scenario.first,
                action="receipt",
            )


def test_archive_keeps_movements_and_cannot_strand_stock(
    client: TestClient, scenario: Scenario, session_factory: sessionmaker[Session]
):
    login(client, scenario, Role.OWNER)
    category = add_category(client)
    body = sample(category)
    product = add_product(client, body)
    branch = f"{API}/branches/{scenario.first}"
    chair = client.post(f"{branch}/locations", json={"name": "Учебное кресло"}).json()[
        "id"
    ]
    balance_key = (scenario.org_id, scenario.first, UUID(chair), UUID(product))
    with session_factory.begin() as session:
        movement = InventoryOperation(
            organization_id=scenario.org_id,
            actor_account_id=scenario.owner_id,
            kind="opening",
            idempotency_key="test-catalog-opening",
            request_digest="0" * 64,
        )
        session.add(movement)
        session.flush()
        session.add(
            InventoryMovement(
                operation_id=movement.id,
                position=0,
                organization_id=scenario.org_id,
                branch_id=scenario.first,
                location_id=UUID(chair),
                product_id=UUID(product),
                quantity_delta=1,
                part="opening",
                quantity_before=None,
                quantity_after=1,
            )
        )
        session.add(
            InventoryBalance(
                organization_id=scenario.org_id,
                branch_id=scenario.first,
                location_id=UUID(chair),
                product_id=UUID(product),
                quantity=1,
                version=1,
            )
        )
    assert (
        client.post(f"{branch}/locations/{chair}/archive").json()["error"]["code"]
        == "location_has_stock"
    )
    assert (
        client.post(f"{API}/products/{product}/archive").json()["error"]["code"]
        == "product_has_stock"
    )
    assert (
        client.put(
            f"{API}/products/{product}", json={**body, "stock_unit": "коробка"}
        ).json()["error"]["code"]
        == "stock_unit_locked"
    )
    assert (
        client.put(
            f"{API}/products/{product}", json={**body, "purpose": "sale"}
        ).json()["error"]["code"]
        == "product_in_use"
    )
    assert client.post(f"{API}/categories/{category}/archive").status_code == 409
    with session_factory.begin() as session:
        balance = session.get_one(InventoryBalance, balance_key)
        movement = InventoryOperation(
            organization_id=scenario.org_id,
            actor_account_id=scenario.owner_id,
            kind="count",
            reason="синтетическая сверка",
            idempotency_key="test-catalog-count",
            request_digest="1" * 64,
        )
        session.add(movement)
        session.flush()
        session.add(
            InventoryMovement(
                operation_id=movement.id,
                position=0,
                organization_id=scenario.org_id,
                branch_id=scenario.first,
                location_id=UUID(chair),
                product_id=UUID(product),
                quantity_delta=-1,
                part="count",
                quantity_before=1,
                quantity_after=0,
            )
        )
        balance.quantity = 0
        balance.version = 2
    assert (
        client.put(
            f"{API}/products/{product}", json={**body, "stock_unit": "коробка"}
        ).status_code
        == 409
    )
    assert (
        client.post(f"{branch}/locations/{chair}/archive").json()["archived_at"]
        is not None
    )
    assert (
        client.post(f"{API}/products/{product}/archive").json()["archived_at"]
        is not None
    )
    assert client.post(f"{API}/categories/{category}/archive").status_code == 200
    assert client.get(f"{API}/products").json()["total"] == 0
    assert (
        client.get(f"{API}/products", params={"state": "archived"}).json()["items"][0][
            "id"
        ]
        == product
    )
    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(InventoryMovement)) == 2
        assert session.get_one(InventoryBalance, balance_key).quantity == 0
    for statement in (
        update(InventoryOperation).values(comment="недопустимое изменение"),
        delete(InventoryOperation),
        update(InventoryMovement).values(comment="недопустимое изменение"),
        delete(InventoryMovement),
        text("TRUNCATE inventory_movements, inventory_operations CASCADE"),
    ):
        with (
            pytest.raises(IntegrityError) as failure,
            session_factory.begin() as session,
        ):
            session.execute(statement)
        assert failure.value.orig.sqlstate == "23514"


def test_database_rejects_mismatched_location_and_negative_quantity(
    client: TestClient, scenario: Scenario, session_factory: sessionmaker[Session]
):
    login(client, scenario, Role.OWNER)
    product = add_product(client, sample(add_category(client)))
    locations = defaults(client, scenario.first)
    for branch_id, quantity, constraint in (
        (scenario.second, 5, "fk_inventory_balance_location"),
        (scenario.first, -1, "ck_inventory_balance_quantity"),
    ):
        with (
            pytest.raises(IntegrityError) as failure,
            session_factory.begin() as session,
        ):
            session.add(
                InventoryBalance(
                    organization_id=scenario.org_id,
                    branch_id=branch_id,
                    location_id=UUID(locations["closed"]),
                    product_id=UUID(product),
                    quantity=quantity,
                    version=1,
                )
            )
        assert failure.value.orig.diag.constraint_name == constraint


def test_openapi_is_available_only_in_local_configuration(
    client: TestClient, postgres_url: str
):
    assert f"{API}/products" in client.get("/openapi.json").json()["paths"]
    with TestClient(
        create_app(Settings(database_url=postgres_url, environment="production"))
    ) as production:
        assert production.get("/openapi.json").status_code == 404


def test_upgrade_preserves_existing_branch_and_creates_only_default_locations(
    bare_postgres_url: str, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("BARBEROPT_DATABASE_URL", bare_postgres_url)
    config = Config(ALEMBIC_INI)
    command.upgrade(config, "0006_dikidi_excel_aliases")
    engine = create_database_engine(bare_postgres_url)
    try:
        with Session(engine) as session, session.begin():
            organization = Organization(
                slug="old-test-scope", name="тестовая организация"
            )
            session.add(organization)
            session.flush()
            branch = Branch(
                organization_id=organization.id, code="existing", name="тестовый филиал"
            )
            session.add(branch)
            session.flush()
            branch_id = branch.id
        command.upgrade(config, "head")
        command.check(config)
        with Session(engine) as session:
            assert session.get_one(Branch, branch_id).code == "existing"
            kinds = session.scalars(
                select(InventoryLocation.kind).where(
                    InventoryLocation.branch_id == branch_id
                )
            )
            assert set(kinds) == {"closed", "common"}
            assert (
                session.scalar(select(func.count()).select_from(InventoryBalance)) == 0
            )
        command.downgrade(config, "0006_dikidi_excel_aliases")
        with Session(engine) as session:
            assert session.get_one(Branch, branch_id).code == "existing"
            assert (
                session.scalar(
                    text(
                        "select to_regprocedure('inventory_reject_history_mutation()')"
                    )
                )
                is None
            )
    finally:
        engine.dispose()
