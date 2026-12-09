import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from secrets import token_urlsafe

import pytest
from sqlalchemy import func, select

from barberopt.auth.models import Account
from barberopt.inventory import demo
from barberopt.inventory.catalog import create_product
from barberopt.inventory.catalog_import import CatalogError
from barberopt.inventory.catalog_schemas import ProductCreate
from barberopt.inventory.demo import (
    BRANCH_CODES,
    DEMO_OPENING_KEY,
    DEMO_ORGANIZATION_ID,
    DEMO_OWNER_LOGIN,
    DEMO_SLUG,
    bootstrap_inventory_demo,
    synthetic_catalog,
)
from barberopt.inventory.ledger import post_operation, preview_operation
from barberopt.inventory.models import (
    InventoryBalance,
    InventoryBranchSettings,
    InventoryLocation,
    InventoryMovement,
    InventoryOperation,
    InventoryProduct,
    InventoryStockPolicy,
)
from barberopt.inventory.operations_schemas import PostOperation, Receipt, ReceiptLine
from barberopt.organizations.models import Branch, Organization


def test_demo_opening_from_ledger_stocks_three_branches_only_once(session_factory):
    password = token_urlsafe(24)
    with session_factory.begin() as session:
        other = Organization(slug="separate-dataset", name="Другая учебная организация")
        session.add(other)
        session.flush()
        session.add(
            Branch(organization_id=other.id, code="A1", name="Чужой учебный филиал")
        )

    def seed():
        with session_factory.begin() as session:
            return bootstrap_inventory_demo(
                session,
                password=password,
                chairs_per_branch=2,
                catalog=synthetic_catalog(),
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, replay = list(pool.map(lambda _: seed(), range(2)))
    assert Counter((first["state"], replay["state"])) == {
        "seeded": 1,
        "already_seeded": 1,
    }
    assert sorted((first["opening_rows"], replay["opening_rows"])) == [0, 36]

    with session_factory.begin() as session:
        branches = {
            branch.code: branch.id
            for branch in session.scalars(
                select(Branch).where(Branch.organization_id == DEMO_ORGANIZATION_ID)
            )
        }
        assert set(branches) == set(BRANCH_CODES)
        balances = session.execute(
            select(InventoryLocation.kind, InventoryBalance.quantity).join(
                InventoryBalance, InventoryLocation.id == InventoryBalance.location_id
            )
        )
        assert Counter(balances) == {
            ("closed", 5): 9,
            ("common", 0): 9,
            ("chair", 0): 18,
        }

        opening = session.scalar(select(InventoryOperation))
        assert opening.idempotency_key == DEMO_OPENING_KEY
        assert opening.kind == "opening"
        movements = session.scalars(select(InventoryMovement)).all()
        assert len(movements) == 36
        assert all(movement.quantity_before is None for movement in movements)
        assert Counter(row.quantity_delta for row in movements) == {5: 9, 0: 27}
        settings = session.scalars(select(InventoryBranchSettings)).all()
        assert len(settings) == 3 and all(
            row.recent_restock_minutes == 30 for row in settings
        )
        policies = session.scalars(select(InventoryStockPolicy)).all()
        assert len(policies) == 9
        assert {(row.minimum_quantity, row.target_quantity) for row in policies} == {
            (2, 5)
        }

        owner = session.scalar(select(Account).where(Account.email == DEMO_OWNER_LOGIN))
        original_hash = owner.password_hash
        dye = session.scalar(
            select(InventoryProduct).where(
                InventoryProduct.organization_id == DEMO_ORGANIZATION_ID,
                InventoryProduct.stock_unit == "туба",
            )
        )
        receipt = Receipt(
            kind="receipt",
            branch_id=branches["S1"],
            lines=[ReceiptLine(product_id=dye.id, quantity=1, unit="коробка")],
        )
        preview = preview_operation(session, owner, receipt)
        post_operation(
            session,
            owner,
            PostOperation(
                operation=receipt,
                key="demo-test-receipt",
                preview_token=preview.preview_token,
            ),
        )
        recent = create_product(
            session,
            organization_id=DEMO_ORGANIZATION_ID,
            product=ProductCreate(
                category_id=dye.category_id,
                name="Дополнительный учебный товар",
                stock_unit="штука",
                purpose="sale",
            ),
        )
        recent_id = recent.id
        dye_id = dye.id

    with session_factory.begin() as session:
        repeat = bootstrap_inventory_demo(
            session,
            password=token_urlsafe(24),
            chairs_per_branch=4,
            catalog=synthetic_catalog(),
        )
        assert repeat["state"] == "already_seeded"
        assert session.scalar(select(func.count()).select_from(InventoryLocation)) == 12
        assert session.scalar(select(func.count()).select_from(InventoryOperation)) == 2
        owner = session.scalar(select(Account).where(Account.email == DEMO_OWNER_LOGIN))
        assert owner.password_hash == original_hash
        assert (
            session.scalar(
                select(func.count())
                .select_from(InventoryBalance)
                .where(InventoryBalance.product_id == recent_id)
            )
            == 0
        )
        stocked = session.scalar(
            select(InventoryBalance.quantity)
            .join(
                InventoryLocation, InventoryLocation.id == InventoryBalance.location_id
            )
            .where(
                InventoryBalance.branch_id == branches["S1"],
                InventoryBalance.product_id == dye_id,
                InventoryLocation.kind == "closed",
            )
        )
        assert stocked == 8


def test_demo_never_adopts_an_existing_organization_with_the_same_slug(session_factory):
    with session_factory.begin() as session:
        session.add(Organization(slug=DEMO_SLUG, name="Другая учебная организация"))
    with (
        pytest.raises(CatalogError, match="demo_scope_conflict"),
        session_factory.begin() as session,
    ):
        bootstrap_inventory_demo(
            session,
            password=token_urlsafe(24),
            chairs_per_branch=2,
            catalog=synthetic_catalog(),
        )
    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Organization)) == 1
        assert session.scalar(select(func.count()).select_from(InventoryOperation)) == 0


def test_demo_cli_rejects_production_before_credentials_or_database(
    monkeypatch, capsys
):
    monkeypatch.setenv("BARBEROPT_ENVIRONMENT", "production")
    monkeypatch.setenv(
        "BARBEROPT_DATABASE_URL", "postgresql+psycopg://127.0.0.1/barberopt_test"
    )
    monkeypatch.setattr(sys, "argv", ["demo", "--password-stdin"])

    def unexpected(*_args, **_kwargs):
        pytest.fail("demo rejected before database access")

    monkeypatch.setattr(demo, "create_database_engine", unexpected)
    assert demo.main() == 2
    assert capsys.readouterr().err == "dedicated_local_database_required\n"
