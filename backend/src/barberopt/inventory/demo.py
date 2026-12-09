"""Explicit, transactional bootstrap for a dedicated local inventory demo."""

import argparse
import hashlib
import json
import sys
from getpass import getpass
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from barberopt.auth.models import Account, Role
from barberopt.auth.security import password_hasher, validate_new_password
from barberopt.config import Settings
from barberopt.db import create_database_engine
from barberopt.errors import APIError
from barberopt.inventory.catalog_import import (
    CatalogError,
    CatalogRow,
    ProductData,
    apply_catalog,
    load_prepared_catalog,
    local_database_url,
    plan_workbook,
)
from barberopt.organizations.models import Branch, Organization
from barberopt.staff.models import Employee, EmployeeBranch

DEMO_ORGANIZATION_ID = UUID("5f0cc635-20b4-5261-a642-c82df38248c5")
DEMO_SLUG = "barberopt-inventory-demo"
DEMO_OWNER_LOGIN = "inventory-owner@barberopt.test"
CATALOG_DEMO_ORGANIZATION_ID = UUID("200c51a7-6ed0-50e8-a3aa-13a3d8ad0a58")
CATALOG_DEMO_SLUG = "barberopt-inventory-catalog-demo"
CATALOG_DEMO_OWNER_LOGIN = "inventory-catalog-owner@barberopt.test"
CATALOG_DEMO_MASTER_LOGIN = "inventory-catalog-master@barberopt.test"
DEMO_OPENING_KEY = "inventory-demo-opening-v1"
BRANCH_CODES = ("S1", "S2", "S3")
OPENING_STOCK = 5
MINIMUM_STOCK = 2
TARGET_STOCK = 5
RECENT_RESTOCK_MINUTES = 30
MAX_CHAIRS = 12


def synthetic_catalog() -> tuple[CatalogRow, ...]:
    products = (
        ProductData(
            category="Учебные материалы",
            name="Учебный краситель",
            variant="Тон A",
            brand="Демо",
            packaging="40 мл",
            stock_unit="туба",
            purpose="work",
            purchase_unit="коробка",
            purchase_factor=3,
        ),
        ProductData(
            category="Учебная косметика",
            name="Учебный шампунь",
            brand="Демо",
            packaging="флакон 250 мл",
            stock_unit="флакон",
            purpose="both",
        ),
        ProductData(
            category="Учебные расходники",
            name="Учебные салфетки",
            brand="Демо",
            packaging="пачка 50 шт.",
            stock_unit="пачка",
            purpose="work",
        ),
    )
    return tuple(
        CatalogRow(
            row,
            hashlib.sha256(f"demo-catalog-v1:{row}".encode()).hexdigest(),
            product,
            (),
            (),
        )
        for row, product in enumerate(products, 1)
    )


def bootstrap_inventory_demo(
    session: Session,
    *,
    password: str,
    chairs_per_branch: int,
    catalog: tuple[CatalogRow, ...],
    source_sha256: str | None = None,
) -> dict[str, int | str]:
    from barberopt.inventory.configuration import (
        create_location,
        ensure_default_locations,
        put_branch_settings,
        put_stock_policy,
    )
    from barberopt.inventory.ledger import OpeningAmount, post_opening
    from barberopt.inventory.models import InventoryOperation, InventoryProduct

    if type(chairs_per_branch) is not int or not 1 <= chairs_per_branch <= MAX_CHAIRS:
        raise CatalogError("invalid_chair_count")
    validate_new_password(password)

    organization_id, slug, owner_login = (
        (CATALOG_DEMO_ORGANIZATION_ID, CATALOG_DEMO_SLUG, CATALOG_DEMO_OWNER_LOGIN)
        if source_sha256 is not None
        else (DEMO_ORGANIZATION_ID, DEMO_SLUG, DEMO_OWNER_LOGIN)
    )
    statement = insert(Organization).values(
        id=organization_id,
        slug=slug,
        name="Складское демо БАРБЕРОПТ",
        timezone="Europe/Moscow",
    )
    created = session.scalar(
        statement.on_conflict_do_nothing().returning(Organization.id)
    )
    if created is None:
        organization = session.get(Organization, organization_id)
        if organization is None or organization.slug != slug:
            raise CatalogError("demo_scope_conflict")
        opening = session.scalar(
            select(InventoryOperation.id).where(
                InventoryOperation.organization_id == organization_id,
                InventoryOperation.idempotency_key == DEMO_OPENING_KEY,
                InventoryOperation.kind == "opening",
            )
        )
        if opening is None:
            raise CatalogError("demo_scope_conflict")
        return {
            "state": "already_seeded",
            "organization_id": str(organization.id),
            "opening_rows": 0,
            "prices_applied": 0,
        }
    ready = tuple(row for row in catalog if row.ready)
    if not ready:
        raise CatalogError("no_confirmed_demo_products")

    actions = apply_catalog(
        session, organization_id=created, rows=ready, source_sha256=source_sha256
    )
    if actions["created"] != len(ready):
        raise CatalogError("invalid_demo_catalog")
    products = tuple(
        session.scalars(
            select(InventoryProduct)
            .where(InventoryProduct.organization_id == created)
            .order_by(InventoryProduct.id)
        )
    )
    owner = Account(
        organization_id=created,
        email=owner_login,
        role=Role.OWNER,
        password_hash=password_hasher.hash(password),
    )
    branches = [
        Branch(organization_id=created, code=code, name=f"Демо филиал {code}")
        for code in BRANCH_CODES
    ]
    session.add_all([owner, *branches])
    session.flush()
    if source_sha256 is not None:
        employee = Employee(organization_id=created, name="Мастер складского демо")
        session.add(employee)
        session.flush()
        session.add(
            Account(
                organization_id=created,
                email=CATALOG_DEMO_MASTER_LOGIN,
                role=Role.MASTER,
                employee_id=employee.id,
                password_hash=password_hasher.hash(password),
            )
        )
        session.add_all(
            EmployeeBranch(
                organization_id=created, branch_id=branch.id, employee_id=employee.id
            )
            for branch in branches
        )

    amounts = []
    for branch in branches:
        closed, common = ensure_default_locations(
            session, organization_id=created, branch_id=branch.id
        )
        locations = [(closed, OPENING_STOCK), (common, 0)]
        for number in range(1, chairs_per_branch + 1):
            chair = create_location(
                session,
                organization_id=created,
                branch_id=branch.id,
                kind="chair",
                name=f"Кресло {number}",
            )
            locations.append((chair, 0))
        put_branch_settings(
            session,
            organization_id=created,
            branch_id=branch.id,
            recent_restock_minutes=RECENT_RESTOCK_MINUTES,
        )
        for product in products:
            put_stock_policy(
                session,
                organization_id=created,
                branch_id=branch.id,
                product_id=product.id,
                minimum_quantity=MINIMUM_STOCK,
                target_quantity=TARGET_STOCK,
            )
            amounts.extend(
                OpeningAmount(
                    location_id=location.id, product_id=product.id, quantity=quantity
                )
                for location, quantity in locations
                if product.camouflage_system is None or location.kind != "chair"
            )

    post_opening(
        session,
        owner,
        key=DEMO_OPENING_KEY,
        amounts=amounts,
        reason="Начальные демонстрационные остатки",
    )
    return {
        "state": "seeded",
        "organization_id": str(created),
        "branches": len(branches),
        "products": len(products),
        "opening_rows": len(amounts),
        "prices_applied": actions["prices_applied"],
    }


def _password(use_stdin: bool) -> str:
    if use_stdin:
        password = sys.stdin.readline(258).rstrip("\r\n")
    elif sys.stdin.isatty():
        password = getpass("пароль аккаунтов складского демо: ")
    else:
        raise CatalogError("demo_password_input_required")
    try:
        validate_new_password(password)
    except ValueError:
        raise CatalogError("invalid_demo_password") from None
    return password


def main() -> int:
    parser = argparse.ArgumentParser(
        description="явно подготовить локальный складской demo"
    )
    parser.add_argument(
        "--chairs-per-branch", type=int, default=2, choices=range(1, MAX_CHAIRS + 1)
    )
    parser.add_argument("--password-stdin", action="store_true")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--workbook", type=Path)
    source.add_argument("--prepared-catalog", type=Path)
    parser.add_argument("--mapping", type=Path)
    args = parser.parse_args()
    if args.mapping is not None and args.workbook is None:
        parser.error("--mapping используется вместе с --workbook")
    try:
        url = local_database_url(Settings())
        plan = None
        if args.workbook is not None:
            plan = plan_workbook(args.workbook, args.mapping)
        elif args.prepared_catalog is not None:
            plan = load_prepared_catalog(args.prepared_catalog)
        catalog = synthetic_catalog() if plan is None else plan.ready
        password = _password(args.password_stdin)
        engine = create_database_engine(url)
        try:
            factory = sessionmaker(engine)
            with factory.begin() as session:
                result = bootstrap_inventory_demo(
                    session,
                    password=password,
                    chairs_per_branch=args.chairs_per_branch,
                    catalog=catalog,
                    source_sha256=None if plan is None else plan.source_sha256,
                )
        finally:
            engine.dispose()
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except CatalogError as error:
        print(str(error), file=sys.stderr)
    except ValidationError:
        print("invalid_demo_configuration", file=sys.stderr)
    except APIError as error:
        print(error.code, file=sys.stderr)
    except SQLAlchemyError:
        print("demo_database_error", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
