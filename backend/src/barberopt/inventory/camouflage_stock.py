"""Coordinates integer stock and the measured or calculated content of open packages."""

from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, Role
from barberopt.errors import APIError
from barberopt.inventory.access import lock_inventory, require_branch
from barberopt.inventory.camouflage_stock_models import (
    CamouflagePackage,
    CamouflageVolumeEvent,
)
from barberopt.inventory.camouflage_stock_schemas import (
    MAX_OPEN_PACKAGES,
    CamouflageLegacyReconciliation,
    CamouflageOpeningPreview,
    CamouflageShortage,
    CorrectCamouflageVolume,
    OpenCamouflage,
    PostCamouflageOpening,
    ReportCamouflageEmpty,
)
from barberopt.inventory.ledger import (
    BalanceKey,
    Intent,
    Scope,
    _balances,
    _json,
    _recent_context,
    _record,
    _replay,
    _simulate,
    _warning,
)
from barberopt.inventory.models import (
    MAX_QUANTITY,
    InventoryBalance,
    InventoryLocation,
    InventoryOperation,
    InventoryProduct,
)


@dataclass(frozen=True)
class StockState:
    product: InventoryProduct
    warehouse: InventoryLocation
    common: InventoryLocation
    closed_balance: InventoryBalance | None
    work_balance: InventoryBalance | None
    packages: tuple[CamouflagePackage, ...]

    @property
    def closed_packages(self) -> int | None:
        return self.closed_balance.quantity if self.closed_balance is not None else None

    @property
    def open_packages(self) -> int | None:
        return self.work_balance.quantity if self.work_balance is not None else None

    @property
    def work_version(self) -> int | None:
        return self.work_balance.version if self.work_balance is not None else None

    @property
    def verified(self) -> bool:
        return self.open_packages == len(self.packages)

    @property
    def available_ml(self) -> int | None:
        if not self.verified:
            return None
        return sum(
            package.remaining_ml
            for package in self.packages
            if package.reported_empty_at is None
        )

    @property
    def version_fields(self) -> tuple:
        return (
            self.product.id,
            self.product.camouflage_system,
            self.product.camouflage_component,
            self.product.container_capacity_ml,
            self.product.purpose,
            self.warehouse.id,
            self.closed_packages,
            self.closed_balance.version if self.closed_balance is not None else None,
            self.common.id,
            self.open_packages,
            self.work_version,
            [
                (p.id, p.version, p.remaining_ml, p.capacity_ml, p.reported_empty_at)
                for p in self.packages
            ],
        )


@dataclass(frozen=True)
class MaterialPlan:
    stock: StockState
    required_ml: int
    open_packages: int


@dataclass(frozen=True)
class ConsumptionPlan:
    branch_id: UUID
    system: str
    materials: tuple[MaterialPlan, MaterialPlan]
    fingerprint: str
    shortages: tuple[CamouflageShortage, ...]


def read_camouflage_stock(
    session: Session,
    account: Account,
    *,
    branch_id: UUID,
    product_id: UUID,
    action: str = "read",
) -> StockState:
    scope = Scope(session, account, action, {product_id}, set())
    warehouse = scope.warehouse(branch_id)
    product = scope.product(product_id, "work" if action == "issue" else None)
    if (
        product.camouflage_system is None
        or product.camouflage_component is None
        or product.container_capacity_ml is None
    ):
        raise APIError(
            422,
            "camouflage_product_required",
            "нужен каталогизированный материал камуфляжа",
        )
    common = session.scalar(
        select(InventoryLocation).where(
            InventoryLocation.organization_id == account.organization_id,
            InventoryLocation.branch_id == branch_id,
            InventoryLocation.kind == "common",
            InventoryLocation.archived_at.is_(None),
        )
    )
    if common is None:
        raise APIError(409, "inventory_location_unavailable", "общая зона недоступна")
    scope_key = account.organization_id, branch_id
    closed = session.get(InventoryBalance, (*scope_key, warehouse.id, product_id))
    work = session.get(InventoryBalance, (*scope_key, common.id, product_id))
    packages = session.scalars(
        select(CamouflagePackage)
        .where(
            CamouflagePackage.organization_id == account.organization_id,
            CamouflagePackage.branch_id == branch_id,
            CamouflagePackage.location_id == common.id,
            CamouflagePackage.product_id == product_id,
            CamouflagePackage.closed_at.is_(None),
        )
        .order_by(
            CamouflagePackage.opened_at,
            CamouflagePackage.opening_operation_id,
            CamouflagePackage.opening_position,
        )
    ).all()
    return StockState(product, warehouse, common, closed, work, tuple(packages))


def _digest(*values: object) -> str:
    return sha256(_json(values)).hexdigest()


def _shortage(material: MaterialPlan) -> CamouflageShortage | None:
    stock = material.stock
    available = stock.available_ml
    if available is None:
        code = "needs_reconciliation"
    elif material.open_packages and (
        stock.closed_packages is None or material.open_packages > stock.closed_packages
    ):
        code = "insufficient_closed_packages"
    else:
        available += material.open_packages * stock.product.container_capacity_ml
        if available >= material.required_ml:
            return None
        code = (
            "physical_check_pending"
            if any(package.reported_empty_at is not None for package in stock.packages)
            else "insufficient_volume"
        )
    return CamouflageShortage(
        product_id=stock.product.id,
        component=stock.product.camouflage_component,
        required_ml=material.required_ml,
        available_ml=available,
        missing_ml=max(material.required_ml - available, 0)
        if available is not None
        else None,
        closed_packages=stock.closed_packages,
        requested_open_packages=material.open_packages,
        code=code,
    )


def plan_camouflage_consumption(
    session: Session,
    account: Account,
    *,
    branch_id: UUID,
    system: str,
    dye_product_id: UUID,
    developer_product_id: UUID,
    dye_ml: int,
    developer_ml: int,
    open_dye_packages: int = 0,
    open_developer_packages: int = 0,
) -> ConsumptionPlan:
    """Observe the two materials under the caller's inventory transaction."""
    lock_inventory(session, account.organization_id)
    parts = []
    for component, product_id, required_ml, openings in (
        ("dye", dye_product_id, dye_ml, open_dye_packages),
        ("developer", developer_product_id, developer_ml, open_developer_packages),
    ):
        if (
            type(required_ml) is not int
            or not 1 <= required_ml <= MAX_QUANTITY
            or type(openings) is not int
            or not 0 <= openings <= MAX_OPEN_PACKAGES
        ):
            raise APIError(
                422, "invalid_request", "проверьте объём и число новых упаковок"
            )
        stock = read_camouflage_stock(
            session, account, branch_id=branch_id, product_id=product_id, action="issue"
        )
        if (
            stock.product.camouflage_system != system
            or stock.product.camouflage_component != component
        ):
            raise APIError(
                422,
                "camouflage_component_mismatch",
                "выберите краситель и оксид одной системы",
            )
        parts.append(MaterialPlan(stock, required_ml, openings))
    dye, developer = parts
    fingerprint = _digest(
        "camouflage-consumption-v1",
        account.organization_id,
        account.id,
        branch_id,
        system,
        [
            (part.stock.version_fields, part.required_ml, part.open_packages)
            for part in parts
        ],
    )
    return ConsumptionPlan(
        branch_id,
        system,
        (dye, developer),
        fingerprint,
        tuple(result for part in parts if (result := _shortage(part)) is not None),
    )


def _raise_shortages(shortages: tuple[CamouflageShortage, ...]) -> None:
    if shortages:
        raise APIError(
            409,
            "camouflage_stock_shortage",
            "проверьте фактический запас материалов для камуфляжа",
            details={"shortages": [item.model_dump(mode="json") for item in shortages]},
        )


def _open_intents(stock: StockState, quantity: int) -> list[Intent]:
    if not quantity:
        return []
    return [
        Intent(stock.warehouse, stock.product, "issue_out", -quantity),
        Intent(stock.common, stock.product, "issue_in", quantity),
    ]


@dataclass(frozen=True)
class Portion:
    package: CamouflagePackage | None
    before_ml: int
    taken_ml: int

    @property
    def after_ml(self) -> int:
        return self.before_ml - self.taken_ml


def _fifo(material: MaterialPlan) -> list[Portion]:
    remaining = material.required_ml
    candidates = [
        (package, package.remaining_ml)
        for package in material.stock.packages
        if package.reported_empty_at is None
    ]
    candidates.extend(
        [(None, material.stock.product.container_capacity_ml)] * material.open_packages
    )
    portions = []
    for package, before in candidates:
        take = min(remaining, before)
        if take or package is None:
            portions.append(Portion(package, before, take))
        remaining -= take
    assert remaining == 0, "an approved plan must cover the required volume"
    return portions


class VolumeWriter:
    """Record package changes and their history under an existing stock operation."""

    def __init__(self, session: Session, operation: InventoryOperation) -> None:
        self.session = session
        self.operation = operation
        self.opening_position = 0
        self.events: list[CamouflageVolumeEvent] = []

    def event(
        self, package: CamouflagePackage, action: str, before: int | None, after: int
    ) -> None:
        self.events.append(
            CamouflageVolumeEvent(
                operation_id=self.operation.id,
                organization_id=self.operation.organization_id,
                position=len(self.events) + 1,
                package_id=package.id,
                action=action,
                delta_ml=after - (before or 0),
                remaining_before_ml=before,
                remaining_after_ml=after,
            )
        )

    def open(
        self, stock: StockState, remaining_ml: int, *, action: str = "open"
    ) -> CamouflagePackage:
        self.opening_position += 1
        package = CamouflagePackage(
            id=uuid4(),
            organization_id=self.operation.organization_id,
            branch_id=stock.common.branch_id,
            location_id=stock.common.id,
            product_id=stock.product.id,
            opening_operation_id=self.operation.id,
            opening_position=self.opening_position,
            capacity_ml=stock.product.container_capacity_ml,
            remaining_ml=remaining_ml,
            version=1,
            opened_at=self.operation.occurred_at,
        )
        self.session.add(package)
        self.event(package, action, None, remaining_ml)
        return package

    def change(self, package: CamouflagePackage, action: str, after: int) -> None:
        self.event(package, action, package.remaining_ml, after)
        package.remaining_ml = after
        package.version += 1
        package.reported_empty_at = (
            self.operation.occurred_at if action == "reported_empty" else None
        )
        package.closed_at = self.operation.occurred_at if not after else None

    def flush(self) -> None:
        self.session.flush()
        self.session.add_all(self.events)
        self.session.flush()


def post_camouflage_consumption(
    session: Session,
    account: Account,
    *,
    plan: ConsumptionPlan,
    key: str,
    request_digest: str,
) -> InventoryOperation:
    """Post one pair of materials, within the procedure's transaction."""
    lock_inventory(session, account.organization_id)
    require_branch(session, account, plan.branch_id)
    existing = _replay(session, account, key, request_digest)
    if existing is not None:
        return existing
    dye, developer = plan.materials
    current = plan_camouflage_consumption(
        session,
        account,
        branch_id=plan.branch_id,
        system=plan.system,
        dye_product_id=dye.stock.product.id,
        developer_product_id=developer.stock.product.id,
        dye_ml=dye.required_ml,
        developer_ml=developer.required_ml,
        open_dye_packages=dye.open_packages,
        open_developer_packages=developer.open_packages,
    )
    _require_matching_preview(plan.fingerprint, current.fingerprint)
    _raise_shortages(current.shortages)

    batches = [(material, _fifo(material)) for material in current.materials]
    intents = []
    for material, portions in batches:
        stock = material.stock
        intents.extend(_open_intents(stock, material.open_packages))
        exhausted = sum(portion.after_ml == 0 for portion in portions)
        if exhausted:
            intents.append(Intent(stock.common, stock.product, "consume", -exhausted))
    operation = _record_volume(
        session, account, key, request_digest, "camouflage_consume", intents
    )
    writer = VolumeWriter(session, operation)
    for material, portions in batches:
        for portion in portions:
            package = portion.package
            if package is None:
                package = writer.open(material.stock, portion.before_ml)
            if portion.taken_ml:
                writer.change(package, "procedure", portion.after_ml)
    writer.flush()
    return operation


def _require_matching_preview(provided: str, expected: str) -> None:
    if not compare_digest(provided, expected):
        raise APIError(409, "inventory_stale_preview", "обновите предпросмотр")


def _record_volume(
    session: Session,
    account: Account,
    key: str,
    request_digest: str,
    kind: str,
    intents: list[Intent],
    *,
    reason: str | None = None,
    comment: str | None = None,
    balances: dict[BalanceKey, InventoryBalance] | None = None,
) -> InventoryOperation:
    if balances is None:
        balances = _balances(session, account.organization_id, intents)
    return _record(
        session,
        account,
        key=key,
        request_digest=request_digest,
        kind=kind,
        reason=reason,
        comment=comment,
        movements=_simulate(intents, balances),
        balances=balances,
    )


def _opening_state(
    session: Session,
    account: Account,
    request: OpenCamouflage,
    *,
    expected: str | None = None,
) -> tuple[
    StockState,
    list[Intent],
    dict[BalanceKey, InventoryBalance],
    CamouflageOpeningPreview,
]:
    stock = read_camouflage_stock(
        session,
        account,
        branch_id=request.branch_id,
        product_id=request.product_id,
        action="issue",
    )
    intents = _open_intents(stock, request.quantity)
    balances = _balances(session, account.organization_id, intents)
    last, window = _recent_context(session, account.organization_id, intents)
    fingerprint = _digest(
        "camouflage-opening-v1",
        account.organization_id,
        account.id,
        request.model_dump(mode="json"),
        stock.version_fields,
        (last.operation_id, last.position) if last is not None else None,
        window,
    )
    if expected is not None:
        _require_matching_preview(expected, fingerprint)
    shortage = _shortage(MaterialPlan(stock, 0, request.quantity))
    if shortage is not None:
        _raise_shortages((shortage,))
    result = CamouflageOpeningPreview(
        preview_token=fingerprint,
        capacity_ml=stock.product.container_capacity_ml,
        additional_ml=stock.product.container_capacity_ml * request.quantity,
        movements=_simulate(intents, balances),
        recent_restock=_warning(last, window),
    )
    return stock, intents, balances, result


def preview_camouflage_opening(
    session: Session, account: Account, request: OpenCamouflage
) -> CamouflageOpeningPreview:
    lock_inventory(session, account.organization_id)
    return _opening_state(session, account, request)[3]


def post_camouflage_opening(
    session: Session, account: Account, command: PostCamouflageOpening
) -> InventoryOperation:
    lock_inventory(session, account.organization_id)
    request = command.opening
    require_branch(session, account, request.branch_id)
    request_digest = _digest("camouflage_open", request.model_dump(mode="json"))
    existing = _replay(session, account, command.key, request_digest)
    if existing is not None:
        return existing
    stock, intents, balances, preview = _opening_state(
        session, account, request, expected=command.preview_token
    )
    if preview.recent_restock is not None and not command.acknowledge_recent:
        raise APIError(
            409,
            "inventory_recent_restock",
            "подтвердите повторное пополнение материала",
        )
    operation = _record_volume(
        session,
        account,
        command.key,
        request_digest,
        "camouflage_open",
        intents,
        comment=request.comment,
        balances=balances,
    )
    writer = VolumeWriter(session, operation)
    for _ in range(request.quantity):
        writer.open(stock, stock.product.container_capacity_ml)
    writer.flush()
    return operation


def _require_owner(account: Account) -> None:
    if account.role != Role.OWNER:
        raise APIError(403, "inventory_forbidden", "недостаточно складских полномочий")


def reconcile_camouflage_legacy(
    session: Session, account: Account, request: CamouflageLegacyReconciliation
) -> InventoryOperation:
    _require_owner(account)
    lock_inventory(session, account.organization_id)
    require_branch(session, account, request.branch_id)
    request_digest = _digest(
        "camouflage_reconcile", request.model_dump(mode="json", exclude={"key"})
    )
    existing = _replay(session, account, request.key, request_digest)
    if existing is not None:
        return existing
    stock = read_camouflage_stock(
        session,
        account,
        branch_id=request.branch_id,
        product_id=request.product_id,
        action="issue",
    )
    if stock.work_version != request.expected_version:
        raise APIError(
            409, "inventory_stale_preview", "повторите сверку физического запаса"
        )
    if stock.verified or stock.packages:
        raise APIError(
            409,
            "camouflage_reconciliation_unavailable",
            "начальная сверка здесь недоступна",
        )
    if any(
        ml > stock.product.container_capacity_ml for ml in request.measured_remaining_ml
    ):
        raise APIError(
            422,
            "camouflage_capacity_exceeded",
            "остаток превышает вместимость упаковки",
        )

    # The measured package count is a real observation, including a confirmed zero.
    intents = [
        Intent(
            stock.common,
            stock.product,
            "count",
            len(request.measured_remaining_ml),
            expected_version=request.expected_version,
        )
    ]
    operation = _record_volume(
        session,
        account,
        request.key,
        request_digest,
        "camouflage_reconcile",
        intents,
        reason=request.reason,
    )
    writer = VolumeWriter(session, operation)
    for ml in request.measured_remaining_ml:
        writer.open(stock, ml, action="legacy_reconcile")
    writer.flush()
    return operation


def get_camouflage_package(
    session: Session, account: Account, package_id: UUID
) -> CamouflagePackage:
    package = session.scalar(
        select(CamouflagePackage).where(
            CamouflagePackage.organization_id == account.organization_id,
            CamouflagePackage.id == package_id,
        )
    )
    if package is None:
        raise APIError(404, "camouflage_package_unavailable", "упаковка недоступна")
    require_branch(session, account, package.branch_id)
    return package


def change_camouflage_package(
    session: Session,
    account: Account,
    *,
    package_id: UUID,
    request: CorrectCamouflageVolume | ReportCamouflageEmpty,
) -> InventoryOperation:
    correcting = isinstance(request, CorrectCamouflageVolume)
    if correcting:
        _require_owner(account)
    elif account.role not in {Role.OWNER, Role.MASTER}:
        raise APIError(403, "inventory_forbidden", "недостаточно складских полномочий")

    lock_inventory(session, account.organization_id)
    package = get_camouflage_package(session, account, package_id)
    kind = "camouflage_correct" if correcting else "camouflage_report"
    request_digest = _digest(
        kind, package_id, request.model_dump(mode="json", exclude={"key"})
    )
    existing = _replay(session, account, request.key, request_digest)
    if existing is not None:
        return existing
    if package.version != request.expected_version:
        raise APIError(409, "inventory_stale_preview", "обновите состояние упаковки")
    if not correcting and (
        package.closed_at is not None or package.reported_empty_at is not None
    ):
        raise APIError(
            409, "camouflage_package_unavailable", "упаковка уже закрыта или отмечена"
        )
    stock = read_camouflage_stock(
        session,
        account,
        branch_id=package.branch_id,
        product_id=package.product_id,
        action="issue",
    )
    if not stock.verified or package.location_id != stock.common.id:
        raise APIError(
            409, "camouflage_stock_inconsistent", "нужна сверка упаковок с остатком"
        )
    after = (
        request.actual_remaining_ml
        if isinstance(request, CorrectCamouflageVolume)
        else package.remaining_ml
    )
    if after > package.capacity_ml:
        raise APIError(
            422,
            "camouflage_capacity_exceeded",
            "остаток превышает вместимость упаковки",
        )
    intents = []
    if package.closed_at is not None:
        if not after:
            raise APIError(
                409, "camouflage_package_unavailable", "упаковка уже закрыта"
            )
        intents.append(
            Intent(
                stock.common,
                stock.product,
                "count",
                stock.open_packages + 1,
                expected_version=stock.work_version,
            )
        )
    elif not after:
        intents.append(Intent(stock.common, stock.product, "consume", -1))
    operation = _record_volume(
        session,
        account,
        request.key,
        request_digest,
        kind,
        intents,
        reason=request.reason,
    )
    writer = VolumeWriter(session, operation)
    writer.change(package, "correction" if correcting else "reported_empty", after)
    writer.flush()
    return operation
