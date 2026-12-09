"""Inventory queries restricted to the account's existing branch scope."""

from collections import defaultdict
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import and_, exists, func, or_, select, true
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, Role
from barberopt.errors import APIError
from barberopt.inventory.access import (
    accessible_branch_ids,
    lock_inventory,
    require_branch,
)
from barberopt.inventory.ledger import latest_movement, operation_view
from barberopt.inventory.models import (
    InventoryBalance,
    InventoryBranchSettings,
    InventoryLocation,
    InventoryMovement,
    InventoryOperation,
    InventoryProduct,
    InventoryStockPolicy,
)
from barberopt.inventory.operations_schemas import (
    MovementEvent,
    OperationKind,
    OperationView,
)


class BalanceView(BaseModel):
    branch_id: UUID
    location_id: UUID
    location_name: str
    place: Literal["closed", "common", "chair"]
    product_id: UUID
    product_name: str
    category_id: UUID
    unit: str
    quantity: int | None
    version: int | None


class Totals(BaseModel):
    known_quantity: int
    unknown_places: int
    quantity: int | None


class BalanceSummary(BaseModel):
    product_id: UUID
    product_name: str
    category_id: UUID
    unit: str
    branch_id: UUID | None
    closed: Totals
    in_use: Totals


class OtherStock(BaseModel):
    branch_id: UUID
    location_id: UUID
    quantity: int


class ReplenishmentView(BaseModel):
    balance: BalanceView
    status: Literal["out_of_stock", "low", "unknown"]
    minimum_quantity: int | None
    target_quantity: int | None
    suggested_purchase: int | None
    other_branches: list[OtherStock]


class LastMovement(BaseModel):
    balance: BalanceView
    closed_quantity: int | None
    in_use: Totals
    movement: MovementEvent | None
    last_restock: MovementEvent | None
    warning_minutes: int | None


class ReconciliationMismatch(BaseModel):
    branch_id: UUID
    location_id: UUID
    product_id: UUID
    expected_quantity: int | None
    projected_quantity: int | None


class Reconciliation(BaseModel):
    consistent: bool
    mismatches: list[ReconciliationMismatch]


def _branches(
    session: Session, account: Account, branch_id: UUID | None
) -> frozenset[UUID]:
    if branch_id is not None:
        require_branch(session, account, branch_id)
        return frozenset({branch_id})
    return accessible_branch_ids(session, account)


def _place_for_read(
    session: Session, account: Account, location_id: UUID
) -> InventoryLocation:
    item = session.scalar(
        select(InventoryLocation).where(
            InventoryLocation.organization_id == account.organization_id,
            InventoryLocation.id == location_id,
        )
    )
    if item is None:
        raise APIError(404, "inventory_location_unavailable", "место недоступно")
    require_branch(session, account, item.branch_id)
    return item


def _product_for_read(
    session: Session, account: Account, product_id: UUID
) -> InventoryProduct:
    item = session.scalar(
        select(InventoryProduct).where(
            InventoryProduct.organization_id == account.organization_id,
            InventoryProduct.id == product_id,
        )
    )
    if item is None:
        raise APIError(404, "inventory_product_not_found", "товар не найден")
    return item


def _projection(organization_id: UUID, branches: frozenset[UUID]):
    return (
        select(
            InventoryProduct,
            InventoryLocation,
            InventoryBalance.quantity,
            InventoryBalance.version,
        )
        .join(
            InventoryLocation,
            InventoryLocation.organization_id == InventoryProduct.organization_id,
        )
        .outerjoin(
            InventoryBalance,
            (InventoryBalance.organization_id == InventoryProduct.organization_id)
            & (InventoryBalance.product_id == InventoryProduct.id)
            & (InventoryBalance.branch_id == InventoryLocation.branch_id)
            & (InventoryBalance.location_id == InventoryLocation.id),
        )
        .where(
            InventoryProduct.organization_id == organization_id,
            InventoryProduct.archived_at.is_(None),
            InventoryLocation.archived_at.is_(None),
            InventoryLocation.branch_id.in_(branches),
        )
    )


def _balance_view(
    product: InventoryProduct,
    location: InventoryLocation,
    quantity: int | None,
    version: int | None,
) -> BalanceView:
    return BalanceView(
        branch_id=location.branch_id,
        location_id=location.id,
        location_name=location.name,
        place=location.kind,
        product_id=product.id,
        product_name=product.name,
        category_id=product.category_id,
        unit=product.stock_unit,
        quantity=quantity,
        version=version,
    )


def list_balances(
    session: Session,
    account: Account,
    *,
    branch_id: UUID | None = None,
    product_id: UUID | None = None,
    category_id: UUID | None = None,
    location_id: UUID | None = None,
    offset: int = 0,
    limit: int = 100,
) -> list[BalanceView]:
    places = _branches(session, account, branch_id)
    query = _projection(account.organization_id, places)
    if location_id is not None:
        location = _place_for_read(session, account, location_id)
        if branch_id is not None and location.branch_id != branch_id:
            raise APIError(
                422, "inventory_wrong_branch", "место принадлежит другому филиалу"
            )
        query = query.where(InventoryLocation.id == location_id)
    if product_id is not None:
        _product_for_read(session, account, product_id)
        query = query.where(InventoryProduct.id == product_id)
    if category_id is not None:
        query = query.where(InventoryProduct.category_id == category_id)
    rows = session.execute(
        query.order_by(
            InventoryLocation.branch_id,
            InventoryLocation.id,
            InventoryProduct.normalized_name,
            InventoryProduct.id,
        )
        .offset(offset)
        .limit(limit)
    )
    return [_balance_view(*row) for row in rows]


def _totals(values: list[int | None], unconfigured: int) -> Totals:
    known = sum(value for value in values if value is not None)
    unknown = unconfigured + sum(value is None for value in values)
    return Totals(
        known_quantity=known,
        unknown_places=unknown,
        quantity=None if unknown else known,
    )


def summarize_balances(
    session: Session,
    account: Account,
    *,
    branch_id: UUID | None = None,
    product_id: UUID | None = None,
    offset: int = 0,
    limit: int = 100,
) -> list[BalanceSummary]:
    branches = _branches(session, account, branch_id)
    if not branches:
        return []
    query = select(InventoryProduct).where(
        InventoryProduct.organization_id == account.organization_id,
        InventoryProduct.archived_at.is_(None),
    )
    if product_id is not None:
        _product_for_read(session, account, product_id)
        query = query.where(InventoryProduct.id == product_id)
    products = session.scalars(
        query.order_by(InventoryProduct.normalized_name, InventoryProduct.id)
        .offset(offset)
        .limit(limit)
    ).all()
    if not products:
        return []
    rows = session.execute(
        _projection(account.organization_id, branches).where(
            InventoryProduct.id.in_([product.id for product in products])
        )
    )
    quantities = defaultdict(list)
    closed_branches, work_branches = set(), set()
    for product, location, quantity, _ in rows:
        is_closed = location.kind == "closed"
        (closed_branches if is_closed else work_branches).add(location.branch_id)
        quantities[(product.id, is_closed)].append(quantity)
    return [
        BalanceSummary(
            product_id=product.id,
            product_name=product.name,
            category_id=product.category_id,
            unit=product.stock_unit,
            branch_id=branch_id,
            closed=_totals(
                quantities[(product.id, True)], len(branches - closed_branches)
            ),
            in_use=_totals(
                quantities[(product.id, False)], len(branches - work_branches)
            ),
        )
        for product in products
    ]


def last_movement(
    session: Session, account: Account, *, product_id: UUID, location_id: UUID
) -> LastMovement:
    # Fetch the quantity and events against one inventory state.
    lock_inventory(session, account.organization_id)
    place = _place_for_read(session, account, location_id)
    product = _product_for_read(session, account, product_id)
    branch_stock = session.execute(
        select(InventoryLocation.kind, InventoryBalance.quantity)
        .outerjoin(
            InventoryBalance,
            (InventoryBalance.organization_id == InventoryLocation.organization_id)
            & (InventoryBalance.branch_id == InventoryLocation.branch_id)
            & (InventoryBalance.location_id == InventoryLocation.id)
            & (InventoryBalance.product_id == product_id),
        )
        .where(
            InventoryLocation.organization_id == account.organization_id,
            InventoryLocation.branch_id == place.branch_id,
            InventoryLocation.archived_at.is_(None),
        )
    ).all()
    closed_quantity = next(
        (quantity for kind, quantity in branch_stock if kind == "closed"), None
    )
    work_quantities = [quantity for kind, quantity in branch_stock if kind != "closed"]
    balance = session.get(
        InventoryBalance,
        (account.organization_id, place.branch_id, location_id, product_id),
    )
    movement = latest_movement(
        session, account.organization_id, product_id, location_id
    )
    restock = latest_movement(
        session, account.organization_id, product_id, location_id, restock_only=True
    )
    warning = session.scalar(
        select(InventoryBranchSettings.recent_restock_minutes).where(
            InventoryBranchSettings.organization_id == account.organization_id,
            InventoryBranchSettings.branch_id == place.branch_id,
        )
    )
    return LastMovement(
        balance=_balance_view(
            product,
            place,
            balance.quantity if balance is not None else None,
            balance.version if balance is not None else None,
        ),
        closed_quantity=closed_quantity,
        in_use=_totals(work_quantities, int(not work_quantities)),
        movement=movement,
        last_restock=restock,
        warning_minutes=warning,
    )


def replenishment(
    session: Session,
    account: Account,
    *,
    branch_id: UUID | None = None,
    include_unknown: bool = False,
    offset: int = 0,
    limit: int = 100,
) -> list[ReplenishmentView]:
    branches = _branches(session, account, branch_id)
    query = (
        _projection(account.organization_id, branches)
        .add_columns(
            InventoryStockPolicy.minimum_quantity, InventoryStockPolicy.target_quantity
        )
        .outerjoin(
            InventoryStockPolicy,
            (InventoryStockPolicy.organization_id == InventoryProduct.organization_id)
            & (InventoryStockPolicy.product_id == InventoryProduct.id)
            & (InventoryStockPolicy.branch_id == InventoryLocation.branch_id),
        )
        .where(
            InventoryLocation.kind == "closed",
            or_(
                InventoryBalance.quantity == 0,
                InventoryBalance.quantity <= InventoryStockPolicy.minimum_quantity,
                and_(
                    true() if include_unknown else False,
                    InventoryBalance.quantity.is_(None),
                    InventoryStockPolicy.product_id.is_not(None),
                ),
            ),
        )
        .order_by(
            InventoryLocation.branch_id,
            InventoryProduct.normalized_name,
            InventoryProduct.id,
        )
        .offset(offset)
        .limit(limit)
    )
    matches = session.execute(query).all()
    if not matches:
        return []
    alternatives = defaultdict(list)
    product_ids = {row[0].id for row in matches}
    stock = session.execute(
        _projection(
            account.organization_id, accessible_branch_ids(session, account)
        ).where(
            InventoryLocation.kind == "closed",
            InventoryProduct.id.in_(product_ids),
            InventoryBalance.quantity > 0,
        )
    )
    for product, place, quantity, _ in stock:
        alternatives[product.id].append(
            OtherStock(
                branch_id=place.branch_id, location_id=place.id, quantity=quantity
            )
        )
    return [
        ReplenishmentView(
            balance=_balance_view(product, place, quantity, version),
            status="unknown"
            if quantity is None
            else ("out_of_stock" if quantity == 0 else "low"),
            minimum_quantity=minimum,
            target_quantity=target,
            suggested_purchase=max(target - quantity, 0)
            if target is not None and quantity is not None
            else None,
            other_branches=[
                other
                for other in alternatives[product.id]
                if other.branch_id != place.branch_id
            ],
        )
        for product, place, quantity, version, minimum, target in matches
    ]


def journal(
    session: Session,
    account: Account,
    *,
    branch_id: UUID | None = None,
    product_id: UUID | None = None,
    category_id: UUID | None = None,
    location_id: UUID | None = None,
    actor_account_id: UUID | None = None,
    actor_employee_id: UUID | None = None,
    seller_employee_id: UUID | None = None,
    kind: OperationKind | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    offset: int = 0,
    limit: int = 100,
) -> list[OperationView]:
    if since is not None and until is not None and since >= until:
        raise APIError(422, "inventory_invalid_period", "проверьте границы периода")
    visible = accessible_branch_ids(session, account)
    branches = _branches(session, account, branch_id)
    lines = select(InventoryMovement.operation_id).where(
        InventoryMovement.organization_id == account.organization_id,
        InventoryMovement.operation_id == InventoryOperation.id,
        InventoryMovement.branch_id.in_(branches),
    )
    if location_id is not None:
        place = _place_for_read(session, account, location_id)
        if branch_id is not None and place.branch_id != branch_id:
            raise APIError(
                422, "inventory_wrong_branch", "место принадлежит другому филиалу"
            )
        lines = lines.where(InventoryMovement.location_id == location_id)
    if product_id is not None:
        _product_for_read(session, account, product_id)
        lines = lines.where(InventoryMovement.product_id == product_id)
    if category_id is not None:
        lines = lines.where(
            InventoryMovement.product_id.in_(
                select(InventoryProduct.id).where(
                    InventoryProduct.organization_id == account.organization_id,
                    InventoryProduct.category_id == category_id,
                )
            )
        )
    query = select(InventoryOperation).where(
        InventoryOperation.organization_id == account.organization_id,
        exists(lines),
    )
    for condition, field in (
        (actor_account_id, InventoryOperation.actor_account_id),
        (actor_employee_id, InventoryOperation.actor_employee_id),
        (seller_employee_id, InventoryOperation.seller_employee_id),
        (kind, InventoryOperation.kind),
    ):
        if condition is not None:
            query = query.where(field == condition)
    if account.role == Role.MASTER:
        query = query.where(InventoryOperation.actor_account_id == account.id)
    if since is not None:
        query = query.where(InventoryOperation.occurred_at >= since)
    if until is not None:
        query = query.where(InventoryOperation.occurred_at < until)
    operations = session.scalars(
        query.order_by(
            InventoryOperation.occurred_at.desc(), InventoryOperation.id.desc()
        )
        .offset(offset)
        .limit(limit)
    ).all()
    if not operations:
        return []
    selected = [operation.id for operation in operations]
    movements = select(InventoryMovement).where(
        InventoryMovement.organization_id == account.organization_id,
        InventoryMovement.operation_id.in_(selected),
    )
    visible_lines = defaultdict(list)
    for row in session.scalars(
        movements.where(InventoryMovement.branch_id.in_(visible)).order_by(
            InventoryMovement.operation_id, InventoryMovement.position
        )
    ):
        visible_lines[row.operation_id].append(row)
    partial = set(
        session.scalars(
            movements.with_only_columns(InventoryMovement.operation_id)
            .where(InventoryMovement.branch_id.not_in(visible))
            .distinct()
        )
    )
    return [
        operation_view(
            operation, visible_lines[operation.id], complete=operation.id not in partial
        )
        for operation in operations
    ]


def reconcile(session: Session, account: Account) -> Reconciliation:
    if account.role != Role.OWNER or account.disabled_at is not None:
        raise APIError(403, "inventory_forbidden", "недостаточно складских полномочий")
    expected = (
        select(
            InventoryMovement.branch_id,
            InventoryMovement.location_id,
            InventoryMovement.product_id,
            func.sum(InventoryMovement.quantity_delta).label("quantity"),
        )
        .where(InventoryMovement.organization_id == account.organization_id)
        .group_by(
            InventoryMovement.branch_id,
            InventoryMovement.location_id,
            InventoryMovement.product_id,
        )
        .subquery()
    )
    projected = (
        select(
            InventoryBalance.branch_id,
            InventoryBalance.location_id,
            InventoryBalance.product_id,
            InventoryBalance.quantity,
        )
        .where(InventoryBalance.organization_id == account.organization_id)
        .subquery()
    )
    query = (
        select(
            func.coalesce(expected.c.branch_id, projected.c.branch_id).label(
                "branch_id"
            ),
            func.coalesce(expected.c.location_id, projected.c.location_id).label(
                "location_id"
            ),
            func.coalesce(expected.c.product_id, projected.c.product_id).label(
                "product_id"
            ),
            expected.c.quantity.label("expected_quantity"),
            projected.c.quantity.label("projected_quantity"),
        )
        .select_from(
            expected.join(
                projected,
                (projected.c.branch_id == expected.c.branch_id)
                & (projected.c.location_id == expected.c.location_id)
                & (projected.c.product_id == expected.c.product_id),
                full=True,
            )
        )
        .where(expected.c.quantity.is_distinct_from(projected.c.quantity))
    )
    mismatches = [
        ReconciliationMismatch.model_validate(row)
        for row in session.execute(
            query.order_by("branch_id", "location_id", "product_id")
        ).mappings()
    ]
    return Reconciliation(consistent=not mismatches, mismatches=mismatches)
