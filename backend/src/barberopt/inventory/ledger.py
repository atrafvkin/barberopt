"""Plan and post append-only movements and their balance projection."""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, Role
from barberopt.errors import APIError
from barberopt.inventory.access import lock_inventory, require_branch
from barberopt.inventory.models import (
    MAX_QUANTITY,
    InventoryBalance,
    InventoryBranchSettings,
    InventoryLocation,
    InventoryMovement,
    InventoryOperation,
    InventoryProduct,
    normalize_label,
)
from barberopt.inventory.operations_schemas import (
    CountLine,
    Finish,
    Issue,
    Move,
    MovementEvent,
    MovementPart,
    MovementView,
    OperationInput,
    OperationPreview,
    OperationView,
    PostOperation,
    Receipt,
    ReceiptLine,
    RecentRestock,
    Replace,
    Sale,
    Transfer,
)
from barberopt.staff.models import Employee

type BalanceKey = tuple[UUID, UUID, UUID]

_RESTOCK_PARTS = ("issue_in", "move_in")
_WORK_PLACES = {"common", "chair"}


@dataclass(frozen=True, slots=True)
class OpeningAmount:
    location_id: UUID
    product_id: UUID
    quantity: int


@dataclass(frozen=True, slots=True)
class Intent:
    location: InventoryLocation
    product: InventoryProduct
    part: MovementPart
    amount: int
    receipt: ReceiptLine | None = None
    factor: int | None = None
    expected_version: int | None = None

    @property
    def key(self) -> BalanceKey:
        return (self.location.branch_id, self.location.id, self.product.id)


class Scope:
    def __init__(
        self,
        session: Session,
        account: Account,
        action: str,
        product_ids: set[UUID],
        location_ids: set[UUID],
    ) -> None:
        self.session = session
        self.account = account
        self.action = action
        self.products = {
            item.id: item
            for item in session.scalars(
                select(InventoryProduct).where(
                    InventoryProduct.organization_id == account.organization_id,
                    InventoryProduct.id.in_(product_ids),
                )
            )
        }
        self.locations = {
            item.id: item
            for item in session.scalars(
                select(InventoryLocation).where(
                    InventoryLocation.organization_id == account.organization_id,
                    InventoryLocation.id.in_(location_ids),
                )
            )
        }
        self.checked_branches: set[UUID] = set()

    def branch(self, branch_id: UUID) -> None:
        if branch_id not in self.checked_branches:
            require_branch(self.session, self.account, branch_id, action=self.action)
            self.checked_branches.add(branch_id)

    def product(self, product_id: UUID, purpose: str | None = None) -> InventoryProduct:
        item = self.products.get(product_id)
        if item is None:
            raise APIError(404, "inventory_product_not_found", "товар не найден")
        if item.archived_at is not None:
            raise APIError(409, "inventory_product_archived", "товар в архиве")
        if purpose is not None and item.purpose not in {purpose, "both"}:
            raise APIError(
                409,
                "inventory_wrong_purpose",
                "назначение товара не допускает операцию",
            )
        return item

    def place(
        self, location_id: UUID, *, branch_id: UUID | None = None, work: bool = False
    ) -> InventoryLocation:
        item = self.locations.get(location_id)
        if item is None:
            raise APIError(404, "inventory_location_unavailable", "место недоступно")
        self.branch(item.branch_id)
        if branch_id is not None and item.branch_id != branch_id:
            raise APIError(
                422, "inventory_wrong_branch", "место принадлежит другому филиалу"
            )
        if item.archived_at is not None or (work and item.kind not in _WORK_PLACES):
            raise APIError(409, "inventory_location_unavailable", "место недоступно")
        return item

    def warehouse(self, branch_id: UUID) -> InventoryLocation:
        self.branch(branch_id)
        item = self.session.scalar(
            select(InventoryLocation).where(
                InventoryLocation.organization_id == self.account.organization_id,
                InventoryLocation.branch_id == branch_id,
                InventoryLocation.kind == "closed",
                InventoryLocation.archived_at.is_(None),
            )
        )
        if item is None:
            raise APIError(
                409, "inventory_location_unavailable", "закрытый склад недоступен"
            )
        return item


def _read_scope(session: Session, account: Account, operation: OperationInput) -> Scope:
    match operation:
        case Receipt():
            products = {line.product_id for line in operation.lines}
            locations: set[UUID] = set()
        case Move():
            products = {operation.product_id}
            locations = {
                operation.source_location_id,
                operation.destination_location_id,
            }
        case Issue() | Replace() | Finish():
            products = {operation.product_id}
            locations = {operation.location_id}
        case Sale() | Transfer():
            products = {operation.product_id}
            locations = set()
        case _:
            products = {line.product_id for line in operation.lines}
            locations = {line.location_id for line in operation.lines}
    return Scope(session, account, operation.kind, products, locations)


def _receipt_factor(product: InventoryProduct, unit: str) -> int:
    if unit == normalize_label(product.stock_unit):
        return 1
    if (
        product.purchase_unit is not None
        and product.purchase_factor is not None
        and unit == normalize_label(product.purchase_unit)
    ):
        return product.purchase_factor
    raise APIError(
        422, "inventory_invalid_unit", "единица поступления не предусмотрена"
    )


def _require_regular_work(product: InventoryProduct) -> None:
    if product.camouflage_system is not None:
        raise APIError(
            409,
            "camouflage_volume_required",
            "для этого материала нужна операция объёмного учёта камуфляжа",
        )


def _counts(
    scope: Scope, lines: Sequence[CountLine | OpeningAmount], *, opening: bool
) -> list[Intent]:
    seen: set[BalanceKey] = set()
    intents: list[Intent] = []
    for line in lines:
        place = scope.place(line.location_id)
        product = scope.product(line.product_id)
        if isinstance(line, OpeningAmount):
            quantity, expected_version = line.quantity, None
        else:
            quantity, expected_version = line.actual_quantity, line.expected_version
        if type(quantity) is not int or not 0 <= quantity <= MAX_QUANTITY:
            raise APIError(422, "inventory_invalid_quantity", "проверьте количество")
        if place.kind != "closed" and (not opening or quantity != 0):
            _require_regular_work(product)
        intent = Intent(
            place,
            product,
            "opening" if opening else "count",
            quantity,
            expected_version=expected_version,
        )
        if intent.key in seen:
            raise APIError(422, "inventory_duplicate_line", "товар и место повторяются")
        seen.add(intent.key)
        intents.append(intent)
    return intents


def _plan(
    session: Session, account: Account, operation: OperationInput
) -> list[Intent]:
    scope = _read_scope(session, account, operation)
    match operation:
        case Receipt():
            place = scope.warehouse(operation.branch_id)
            intents = []
            for line in operation.lines:
                product = scope.product(line.product_id)
                factor = _receipt_factor(product, line.unit)
                intents.append(
                    Intent(
                        place, product, "receipt", line.quantity * factor, line, factor
                    )
                )
            return intents
        case Issue() | Replace():
            place = scope.place(
                operation.location_id, branch_id=operation.branch_id, work=True
            )
            warehouse = scope.warehouse(operation.branch_id)
            product = scope.product(operation.product_id, "work")
            _require_regular_work(product)
            issue = [
                Intent(warehouse, product, "issue_out", -operation.quantity),
                Intent(place, product, "issue_in", operation.quantity),
            ]
            if isinstance(operation, Replace):
                return [Intent(place, product, "consume", -operation.quantity), *issue]
            return issue
        case Finish():
            place = scope.place(
                operation.location_id, branch_id=operation.branch_id, work=True
            )
            product = scope.product(operation.product_id)
            _require_regular_work(product)
            return [Intent(place, product, "consume", -operation.quantity)]
        case Move():
            origin = scope.place(
                operation.source_location_id, branch_id=operation.branch_id, work=True
            )
            destination = scope.place(
                operation.destination_location_id,
                branch_id=operation.branch_id,
                work=True,
            )
            if origin.id == destination.id:
                raise APIError(422, "inventory_same_location", "выберите разные места")
            product = scope.product(operation.product_id)
            _require_regular_work(product)
            return [
                Intent(origin, product, "move_out", -operation.quantity),
                Intent(destination, product, "move_in", operation.quantity),
            ]
        case Transfer():
            if operation.source_branch_id == operation.destination_branch_id:
                raise APIError(422, "inventory_same_branch", "выберите разные филиалы")
            origin = scope.warehouse(operation.source_branch_id)
            destination = scope.warehouse(operation.destination_branch_id)
            product = scope.product(operation.product_id)
            return [
                Intent(origin, product, "transfer_out", -operation.quantity),
                Intent(destination, product, "transfer_in", operation.quantity),
            ]
        case Sale():
            if account.role != Role.MASTER or account.employee_id is None:
                raise APIError(
                    403,
                    "inventory_forbidden",
                    "продажу регистрирует мастер от своего имени",
                )
            place = scope.warehouse(operation.branch_id)
            product = scope.product(operation.product_id, "sale")
            return [Intent(place, product, "sale", -operation.quantity)]
        case _:
            return _counts(scope, operation.lines, opening=False)


def _balances(
    session: Session, organization_id: UUID, intents: Sequence[Intent]
) -> dict[BalanceKey, InventoryBalance]:
    keys = sorted({intent.key for intent in intents})
    return {
        (item.branch_id, item.location_id, item.product_id): item
        for item in session.scalars(
            select(InventoryBalance)
            .where(
                InventoryBalance.organization_id == organization_id,
                tuple_(
                    InventoryBalance.branch_id,
                    InventoryBalance.location_id,
                    InventoryBalance.product_id,
                ).in_(keys),
            )
            .order_by(
                InventoryBalance.branch_id,
                InventoryBalance.location_id,
                InventoryBalance.product_id,
            )
            .with_for_update()
        )
    }


def _simulate(
    intents: Sequence[Intent], balances: dict[BalanceKey, InventoryBalance]
) -> list[MovementView]:
    changes: list[MovementView] = []
    quantities = {key: balance.quantity for key, balance in balances.items()}
    for position, intent in enumerate(intents, start=1):
        if intent.part == "count":
            balance = balances.get(intent.key)
            current_version = balance.version if balance is not None else None
            if intent.expected_version != current_version:
                raise APIError(
                    409,
                    "inventory_stale_preview",
                    "остаток изменился после начала инвентаризации, повторите подсчёт",
                )
        previous = quantities.get(intent.key)
        recorded = 0 if previous is None else previous
        if intent.part == "opening" and previous is not None:
            raise APIError(
                409, "inventory_opening_known", "начальное количество уже известно"
            )
        is_count = intent.part in {"count", "opening"}
        after = intent.amount if is_count else recorded + intent.amount
        if after < 0:
            raise APIError(409, "inventory_insufficient_stock", "недостаточный остаток")
        if after > MAX_QUANTITY:
            raise APIError(
                422, "inventory_invalid_quantity", "количество слишком велико"
            )
        quantities[intent.key] = after
        changes.append(
            MovementView(
                position=position,
                branch_id=intent.key[0],
                location_id=intent.key[1],
                product_id=intent.key[2],
                part=intent.part,
                quantity_delta=after - recorded,
                quantity_before=previous,
                quantity_after=after,
                difference=after - previous
                if is_count and previous is not None
                else None,
                receipt_input_quantity=intent.receipt.quantity
                if intent.receipt
                else None,
                receipt_input_unit=intent.receipt.unit if intent.receipt else None,
                receipt_factor=intent.factor,
                comment=intent.receipt.comment if intent.receipt else None,
            )
        )
    return changes


def movement_view(row: InventoryMovement) -> MovementView:
    return MovementView(
        position=row.position,
        branch_id=row.branch_id,
        location_id=row.location_id,
        product_id=row.product_id,
        part=row.part,
        quantity_delta=row.quantity_delta,
        quantity_before=row.quantity_before,
        quantity_after=row.quantity_after,
        difference=row.quantity_delta
        if row.part == "count" and row.quantity_before is not None
        else None,
        receipt_input_quantity=row.receipt_input_quantity,
        receipt_input_unit=row.receipt_input_unit,
        receipt_factor=row.receipt_factor,
        comment=row.comment,
    )


def movement_event(
    row: InventoryMovement, operation: InventoryOperation, name: str | None
) -> MovementEvent:
    return MovementEvent(
        **movement_view(row).model_dump(),
        operation_id=operation.id,
        operation_kind=operation.kind,
        occurred_at=operation.occurred_at,
        actor_account_id=operation.actor_account_id,
        actor_employee_id=operation.actor_employee_id,
        actor_employee_name=name,
    )


def latest_movement(
    session: Session,
    organization_id: UUID,
    product_id: UUID,
    location_id: UUID,
    *,
    restock_only: bool = False,
) -> MovementEvent | None:
    query = (
        select(InventoryMovement, InventoryOperation, Employee.name)
        .join(
            InventoryOperation,
            (InventoryOperation.id == InventoryMovement.operation_id)
            & (InventoryOperation.organization_id == InventoryMovement.organization_id),
        )
        .outerjoin(
            Employee,
            (Employee.id == InventoryOperation.actor_employee_id)
            & (Employee.organization_id == InventoryOperation.organization_id),
        )
        .where(
            InventoryMovement.organization_id == organization_id,
            InventoryMovement.location_id == location_id,
            InventoryMovement.product_id == product_id,
        )
    )
    if restock_only:
        query = query.where(InventoryMovement.part.in_(_RESTOCK_PARTS))
    match = session.execute(
        query.order_by(
            InventoryOperation.occurred_at.desc(),
            InventoryOperation.id.desc(),
            InventoryMovement.position.desc(),
        ).limit(1)
    ).first()
    return movement_event(*match) if match is not None else None


def _recent_context(
    session: Session, organization_id: UUID, intents: Sequence[Intent]
) -> tuple[MovementEvent | None, int | None]:
    target = next((intent for intent in intents if intent.part == "issue_in"), None)
    if target is None:
        return None, None
    last = latest_movement(
        session,
        organization_id,
        target.product.id,
        target.location.id,
        restock_only=True,
    )
    window = session.scalar(
        select(InventoryBranchSettings.recent_restock_minutes).where(
            InventoryBranchSettings.organization_id == organization_id,
            InventoryBranchSettings.branch_id == target.location.branch_id,
        )
    )
    return last, window


def _warning(last: MovementEvent | None, window: int | None) -> RecentRestock | None:
    if (
        window
        and last is not None
        and last.occurred_at >= datetime.now(UTC) - timedelta(minutes=window)
    ):
        return RecentRestock(movement=last, warning_minutes=window)
    return None


def _json(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode()


def _operation_digest(operation: OperationInput) -> str:
    payload = operation.model_dump(mode="json")
    if isinstance(operation, Sale) and operation.actual_sale_total_kopecks is None:
        # Keep retry keys compatible with sales already recorded by migration 0007.
        payload.pop("actual_sale_total_kopecks")
    return sha256(_json(payload)).hexdigest()


def _snapshot_version(
    account: Account,
    request_digest: str,
    intents: Sequence[Intent],
    balances: dict[BalanceKey, InventoryBalance],
    last: MovementEvent | None,
    window: int | None,
    *,
    suggested_unit_price: int | None = None,
) -> str:
    authoritative_state = [
        (
            intent.key,
            balance.version
            if (balance := balances.get(intent.key)) is not None
            else None,
            balance.quantity if balance is not None else None,
            intent.part,
            intent.amount,
            intent.location.kind,
            intent.product.purpose,
            intent.product.stock_unit,
            intent.product.purchase_unit,
            intent.product.purchase_factor,
        )
        for intent in intents
    ]
    state = (
        "inventory-preview-v1",
        account.organization_id,
        account.id,
        request_digest,
        authoritative_state,
        (last.operation_id, last.position) if last is not None else None,
        window,
    )
    if suggested_unit_price is not None:
        state = (*state, suggested_unit_price)
    return sha256(_json(state)).hexdigest()


def preview_operation(
    session: Session, account: Account, operation: OperationInput
) -> OperationPreview:
    lock_inventory(session, account.organization_id)
    intents = _plan(session, account, operation)
    balances = _balances(session, account.organization_id, intents)
    movements = _simulate(intents, balances)
    last, window = _recent_context(session, account.organization_id, intents)
    price = (
        intents[0].product.retail_price_kopecks if isinstance(operation, Sale) else None
    )
    return OperationPreview(
        preview_token=_snapshot_version(
            account,
            _operation_digest(operation),
            intents,
            balances,
            last,
            window,
            suggested_unit_price=price,
        ),
        movements=movements,
        recent_restock=_warning(last, window),
        suggested_unit_price_kopecks=price,
    )


def _replay(
    session: Session, account: Account, key: str, request_digest: str
) -> InventoryOperation | None:
    existing = session.scalar(
        select(InventoryOperation).where(
            InventoryOperation.organization_id == account.organization_id,
            InventoryOperation.idempotency_key == key,
        )
    )
    if existing is None:
        return None
    if (
        existing.actor_account_id != account.id
        or existing.request_digest != request_digest
    ):
        raise APIError(
            409, "inventory_idempotency_conflict", "ключ операции уже использован"
        )
    branches = session.scalars(
        select(InventoryMovement.branch_id)
        .where(
            InventoryMovement.organization_id == account.organization_id,
            InventoryMovement.operation_id == existing.id,
        )
        .distinct()
    ).all()
    for branch in branches:
        require_branch(session, account, branch, action="read")
    return existing


def _record(
    session: Session,
    account: Account,
    *,
    key: str,
    request_digest: str,
    kind: str,
    reason: str | None,
    comment: str | None,
    movements: Sequence[MovementView],
    balances: dict[BalanceKey, InventoryBalance],
    seller_branch_id: UUID | None = None,
    suggested_unit_price_kopecks: int | None = None,
    actual_sale_total_kopecks: int | None = None,
) -> InventoryOperation:
    operation = InventoryOperation(
        organization_id=account.organization_id,
        kind=kind,
        actor_account_id=account.id,
        actor_employee_id=account.employee_id,
        seller_employee_id=account.employee_id
        if seller_branch_id is not None
        else None,
        seller_branch_id=seller_branch_id,
        suggested_unit_price_kopecks=suggested_unit_price_kopecks,
        actual_sale_total_kopecks=actual_sale_total_kopecks,
        idempotency_key=key,
        request_digest=request_digest,
        reason=reason,
        comment=comment,
        occurred_at=datetime.now(UTC),
    )
    session.add(operation)
    session.flush()
    final_quantities: dict[BalanceKey, int] = {}
    for change in movements:
        final_quantities[(change.branch_id, change.location_id, change.product_id)] = (
            change.quantity_after
        )
        session.add(
            InventoryMovement(
                operation_id=operation.id,
                organization_id=account.organization_id,
                **change.model_dump(exclude={"difference"}),
            )
        )
    for balance_key, quantity in sorted(final_quantities.items()):
        row = balances.get(balance_key)
        if row is not None:
            row.quantity = quantity
            # A count without a difference or an atomic replacement still changes history.
            row.version += 1
        else:
            branch_id, location_id, product_id = balance_key
            session.add(
                InventoryBalance(
                    organization_id=account.organization_id,
                    branch_id=branch_id,
                    location_id=location_id,
                    product_id=product_id,
                    quantity=quantity,
                    version=1,
                )
            )
    session.flush()
    return operation


def operation_view(
    operation: InventoryOperation,
    movements: Sequence[InventoryMovement],
    *,
    complete: bool = True,
) -> OperationView:
    return OperationView(
        id=operation.id,
        kind=operation.kind,
        actor_account_id=operation.actor_account_id,
        actor_employee_id=operation.actor_employee_id,
        seller_employee_id=operation.seller_employee_id,
        seller_branch_id=operation.seller_branch_id,
        suggested_unit_price_kopecks=operation.suggested_unit_price_kopecks,
        actual_sale_total_kopecks=operation.actual_sale_total_kopecks,
        occurred_at=operation.occurred_at,
        reason=operation.reason if complete else None,
        comment=operation.comment if complete else None,
        movements=[movement_view(row) for row in movements],
    )


def posted_operation_view(
    session: Session, operation: InventoryOperation
) -> OperationView:
    rows = session.scalars(
        select(InventoryMovement)
        .where(
            InventoryMovement.organization_id == operation.organization_id,
            InventoryMovement.operation_id == operation.id,
        )
        .order_by(InventoryMovement.position)
    ).all()
    return operation_view(operation, rows)


def post_operation(
    session: Session, account: Account, command: PostOperation
) -> InventoryOperation:
    lock_inventory(session, account.organization_id)
    operation = command.operation
    request_digest = _operation_digest(operation)
    existing = _replay(session, account, command.key, request_digest)
    if existing is not None:
        return existing
    intents = _plan(session, account, operation)
    balances = _balances(session, account.organization_id, intents)
    last, window = _recent_context(session, account.organization_id, intents)
    price = (
        intents[0].product.retail_price_kopecks if isinstance(operation, Sale) else None
    )
    expected = _snapshot_version(
        account,
        request_digest,
        intents,
        balances,
        last,
        window,
        suggested_unit_price=price,
    )
    if not compare_digest(command.preview_token, expected):
        raise APIError(409, "inventory_stale_preview", "обновите предпросмотр")
    if _warning(last, window) is not None and not command.acknowledge_recent:
        raise APIError(
            409,
            "inventory_recent_restock",
            "подтвердите повторное пополнение материала",
        )
    return _record(
        session,
        account,
        key=command.key,
        request_digest=request_digest,
        kind=operation.kind,
        reason=getattr(operation, "reason", None),
        comment=operation.comment,
        movements=_simulate(intents, balances),
        balances=balances,
        seller_branch_id=operation.branch_id if isinstance(operation, Sale) else None,
        suggested_unit_price_kopecks=price,
        actual_sale_total_kopecks=operation.actual_sale_total_kopecks
        if isinstance(operation, Sale)
        else None,
    )


def post_opening(
    session: Session,
    account: Account,
    *,
    key: str,
    amounts: Sequence[OpeningAmount],
    reason: str,
) -> InventoryOperation:
    """Open previously unknown balances in the caller's transaction."""
    if account.role != Role.OWNER:
        raise APIError(403, "forbidden", "недостаточно прав")
    reason = reason.strip()
    if (
        not re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", key)
        or not 1 <= len(reason) <= 500
        or not amounts
    ):
        raise APIError(
            422, "invalid_request", "укажите ключ, причину и начальные количества"
        )
    canonical = sorted(
        (item.location_id, item.product_id, item.quantity) for item in amounts
    )
    request_digest = sha256(_json(("opening", reason, canonical))).hexdigest()
    lock_inventory(session, account.organization_id)
    existing = _replay(session, account, key, request_digest)
    if existing is not None:
        return existing
    scope = Scope(
        session,
        account,
        "opening",
        {line.product_id for line in amounts},
        {line.location_id for line in amounts},
    )
    intents = _counts(scope, amounts, opening=True)
    balances = _balances(session, account.organization_id, intents)
    return _record(
        session,
        account,
        key=key,
        request_digest=request_digest,
        kind="opening",
        reason=reason,
        comment=None,
        movements=_simulate(intents, balances),
        balances=balances,
    )
