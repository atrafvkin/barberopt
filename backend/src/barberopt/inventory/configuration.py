"""Physical locations, chair preferences and the organization's branch policies."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, exists, select
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, AccountBranch, Role
from barberopt.errors import APIError
from barberopt.inventory.access import lock_inventory
from barberopt.inventory.catalog import get_product
from barberopt.inventory.catalog_schemas import (
    AdminCapability,
    AdminGrantsInput,
    ArchiveFilter,
    BranchSettingsInput,
    LocationCreate,
    LocationKind,
    NameInput,
    StockPolicyInput,
)
from barberopt.inventory.models import (
    InventoryAdminGrant,
    InventoryBalance,
    InventoryBranchSettings,
    InventoryChairPreference,
    InventoryLocation,
    InventoryStockPolicy,
    normalize_label,
)
from barberopt.organizations.models import Branch
from barberopt.staff.models import EmployeeBranch

_DEFAULT_LOCATIONS = (("closed", "Закрытый склад"), ("common", "Общая зона"))


def _known_branch(session: Session, organization_id: UUID, branch_id: UUID) -> None:
    if (
        session.scalar(
            select(Branch.id).where(
                Branch.organization_id == organization_id, Branch.id == branch_id
            )
        )
        is None
    ):
        raise APIError(404, "branch_unavailable", "филиал недоступен")


def list_locations(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    state: ArchiveFilter = "active",
    kind: LocationKind | None = None,
) -> list[InventoryLocation]:
    statement = select(InventoryLocation).where(
        InventoryLocation.organization_id == organization_id,
        InventoryLocation.branch_id == branch_id,
    )
    if state != "all":
        statement = statement.where(
            InventoryLocation.archived_at.is_not(None)
            if state == "archived"
            else InventoryLocation.archived_at.is_(None)
        )
    if kind is not None:
        statement = statement.where(InventoryLocation.kind == kind)
    return list(
        session.scalars(
            statement.order_by(InventoryLocation.normalized_name, InventoryLocation.id)
        )
    )


def _find_location(
    session: Session, organization_id: UUID, branch_id: UUID, location_id: UUID
) -> InventoryLocation:
    location = session.scalar(
        select(InventoryLocation).where(
            InventoryLocation.organization_id == organization_id,
            InventoryLocation.branch_id == branch_id,
            InventoryLocation.id == location_id,
        )
    )
    if location is None:
        raise APIError(404, "location_unavailable", "место недоступно")
    return location


def _set_location_name(
    session: Session, location: InventoryLocation, name: str
) -> None:
    normalized = normalize_label(name)
    occupied = select(InventoryLocation.id).where(
        InventoryLocation.organization_id == location.organization_id,
        InventoryLocation.branch_id == location.branch_id,
        InventoryLocation.archived_at.is_(None),
        InventoryLocation.normalized_name == normalized,
    )
    if location.id is not None:
        occupied = occupied.where(InventoryLocation.id != location.id)
    if session.scalar(occupied) is not None:
        raise APIError(
            409, "location_name_conflict", "место с таким названием уже существует"
        )
    location.name = name
    location.normalized_name = normalized


def create_location(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    kind: LocationKind,
    name: str,
) -> InventoryLocation:
    request = LocationCreate(kind=kind, name=name)
    lock_inventory(session, organization_id)
    _known_branch(session, organization_id, branch_id)
    if (
        kind != "chair"
        and session.scalar(
            select(InventoryLocation.id).where(
                InventoryLocation.organization_id == organization_id,
                InventoryLocation.branch_id == branch_id,
                InventoryLocation.kind == kind,
                InventoryLocation.archived_at.is_(None),
            )
        )
        is not None
    ):
        raise APIError(409, "default_location_exists", "основное место уже настроено")
    location = InventoryLocation(
        organization_id=organization_id, branch_id=branch_id, kind=request.kind
    )
    _set_location_name(session, location, request.name)
    session.add(location)
    session.flush()
    return location


def ensure_default_locations(
    session: Session, *, organization_id: UUID, branch_id: UUID
) -> tuple[InventoryLocation, InventoryLocation]:
    lock_inventory(session, organization_id)
    _known_branch(session, organization_id, branch_id)
    existing = {
        location.kind: location
        for location in session.scalars(
            select(InventoryLocation).where(
                InventoryLocation.organization_id == organization_id,
                InventoryLocation.branch_id == branch_id,
                InventoryLocation.kind.in_(("closed", "common")),
                InventoryLocation.archived_at.is_(None),
            )
        )
    }
    for kind, name in _DEFAULT_LOCATIONS:
        if kind not in existing:
            existing[kind] = create_location(
                session,
                organization_id=organization_id,
                branch_id=branch_id,
                kind=kind,
                name=name,
            )
    return existing["closed"], existing["common"]


def rename_location(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    location_id: UUID,
    name: str,
) -> InventoryLocation:
    request = NameInput(name=name)
    lock_inventory(session, organization_id)
    location = _find_location(session, organization_id, branch_id, location_id)
    if location.archived_at is not None:
        raise APIError(409, "location_archived", "место в архиве")
    _set_location_name(session, location, request.name)
    session.flush()
    return location


def archive_location(
    session: Session, *, organization_id: UUID, branch_id: UUID, location_id: UUID
) -> InventoryLocation:
    lock_inventory(session, organization_id)
    location = _find_location(session, organization_id, branch_id, location_id)
    if location.archived_at is not None:
        return location
    if location.kind != "chair":
        raise APIError(
            409, "default_location_required", "филиалу требуется основное место"
        )
    if session.scalar(
        select(
            exists().where(
                InventoryBalance.organization_id == organization_id,
                InventoryBalance.branch_id == branch_id,
                InventoryBalance.location_id == location_id,
                InventoryBalance.quantity > 0,
            )
        )
    ):
        raise APIError(
            409, "location_has_stock", "сначала учитывайте оставшиеся материалы"
        )
    session.execute(
        delete(InventoryChairPreference).where(
            InventoryChairPreference.organization_id == organization_id,
            InventoryChairPreference.branch_id == branch_id,
            InventoryChairPreference.location_id == location_id,
        )
    )
    location.archived_at = datetime.now(UTC)
    session.flush()
    return location


def _employee_membership(
    session: Session, organization_id: UUID, branch_id: UUID, employee_id: UUID
) -> None:
    if (
        session.get(
            EmployeeBranch,
            (organization_id, employee_id, branch_id),
            populate_existing=True,
        )
        is None
    ):
        raise APIError(404, "employee_unavailable", "сотрудник недоступен в филиале")


def chair_preference(
    session: Session, *, organization_id: UUID, branch_id: UUID, employee_id: UUID
) -> UUID | None:
    _employee_membership(session, organization_id, branch_id, employee_id)
    return session.scalar(
        select(InventoryChairPreference.location_id)
        .join(
            InventoryLocation,
            InventoryLocation.id == InventoryChairPreference.location_id,
        )
        .where(
            InventoryChairPreference.organization_id == organization_id,
            InventoryChairPreference.branch_id == branch_id,
            InventoryChairPreference.employee_id == employee_id,
            InventoryLocation.kind == "chair",
            InventoryLocation.archived_at.is_(None),
        )
    )


def set_chair_preference(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    employee_id: UUID,
    location_id: UUID | None,
) -> None:
    lock_inventory(session, organization_id)
    _employee_membership(session, organization_id, branch_id, employee_id)
    current = session.get(
        InventoryChairPreference, (organization_id, branch_id, employee_id)
    )
    if location_id is None:
        if current is not None:
            session.delete(current)
        return
    location = _find_location(session, organization_id, branch_id, location_id)
    if location.kind != "chair" or location.archived_at is not None:
        raise APIError(409, "chair_unavailable", "требуется действующее кресло филиала")
    if current is None:
        current = InventoryChairPreference(
            organization_id=organization_id,
            branch_id=branch_id,
            employee_id=employee_id,
        )
        session.add(current)
    current.location_id = location.id


def put_branch_settings(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    recent_restock_minutes: int | None,
) -> InventoryBranchSettings:
    request = BranchSettingsInput(recent_restock_minutes=recent_restock_minutes)
    lock_inventory(session, organization_id)
    _known_branch(session, organization_id, branch_id)
    settings = session.get(InventoryBranchSettings, (organization_id, branch_id))
    if settings is None:
        settings = InventoryBranchSettings(
            organization_id=organization_id, branch_id=branch_id
        )
        session.add(settings)
    settings.recent_restock_minutes = request.recent_restock_minutes
    session.flush()
    return settings


def put_stock_policy(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    product_id: UUID,
    minimum_quantity: int | None,
    target_quantity: int | None,
) -> InventoryStockPolicy:
    request = StockPolicyInput(
        minimum_quantity=minimum_quantity, target_quantity=target_quantity
    )
    lock_inventory(session, organization_id)
    _known_branch(session, organization_id, branch_id)
    get_product(
        session, organization_id=organization_id, product_id=product_id, active=True
    )
    policy = session.get(InventoryStockPolicy, (organization_id, branch_id, product_id))
    if policy is None:
        policy = InventoryStockPolicy(
            organization_id=organization_id, branch_id=branch_id, product_id=product_id
        )
        session.add(policy)
    policy.minimum_quantity = request.minimum_quantity
    policy.target_quantity = request.target_quantity
    session.flush()
    return policy


def _admin_assignment(
    session: Session, organization_id: UUID, branch_id: UUID, account_id: UUID
) -> None:
    if (
        session.scalar(
            select(Account.id)
            .join(
                AccountBranch,
                (AccountBranch.organization_id == Account.organization_id)
                & (AccountBranch.account_id == Account.id),
            )
            .where(
                Account.organization_id == organization_id,
                Account.id == account_id,
                Account.disabled_at.is_(None),
                Account.role == Role.ADMIN,
                AccountBranch.branch_id == branch_id,
            )
        )
        is None
    ):
        raise APIError(
            404, "admin_unavailable", "действующий администратор филиала недоступен"
        )


def admin_grants(
    session: Session, *, organization_id: UUID, branch_id: UUID, account_id: UUID
) -> list[InventoryAdminGrant]:
    _admin_assignment(session, organization_id, branch_id, account_id)
    return list(
        session.scalars(
            select(InventoryAdminGrant)
            .where(
                InventoryAdminGrant.organization_id == organization_id,
                InventoryAdminGrant.branch_id == branch_id,
                InventoryAdminGrant.account_id == account_id,
            )
            .order_by(InventoryAdminGrant.capability)
        )
    )


def set_admin_grants(
    session: Session,
    *,
    organization_id: UUID,
    branch_id: UUID,
    account_id: UUID,
    capabilities: set[AdminCapability],
) -> list[str]:
    request = AdminGrantsInput(capabilities=capabilities)
    lock_inventory(session, organization_id)
    current = {
        grant.capability: grant
        for grant in admin_grants(
            session,
            organization_id=organization_id,
            branch_id=branch_id,
            account_id=account_id,
        )
    }
    for capability in current.keys() - request.capabilities:
        session.delete(current[capability])
    for capability in request.capabilities - current.keys():
        session.add(
            InventoryAdminGrant(
                organization_id=organization_id,
                branch_id=branch_id,
                account_id=account_id,
                capability=capability,
            )
        )
    session.flush()
    return sorted(request.capabilities)
