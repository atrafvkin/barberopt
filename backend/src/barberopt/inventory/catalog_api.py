from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from sqlalchemy.orm import Session

from barberopt.auth.dependencies import CurrentAccount, OwnerAccount
from barberopt.auth.models import Account, Role
from barberopt.db import DatabaseSession
from barberopt.errors import APIError
from barberopt.inventory import catalog, configuration
from barberopt.inventory.access import lock_inventory, require_branch, require_catalog
from barberopt.inventory.catalog_schemas import (
    MANAGED_PRODUCT_FIELDS,
    AdminGrantsInput,
    AdminGrantsView,
    ArchiveFilter,
    BranchSettingsInput,
    BranchSettingsView,
    CatalogSort,
    CategoryView,
    ChairPreferenceInput,
    ChairPreferenceView,
    DuplicatePreview,
    LocationCreate,
    LocationKind,
    LocationView,
    NameInput,
    ProductCreate,
    ProductPage,
    ProductView,
    Purpose,
    StockPolicyInput,
    StockPolicyView,
)
from barberopt.inventory.models import InventoryBranchSettings, InventoryStockPolicy

router = APIRouter(prefix="/inventory", tags=["inventory catalog and configuration"])

_DUPLICATE_RESPONSE = {
    409: {
        "description": (
            "Catalog conflict. For possible_duplicate, error.details contains the "
            "duplicate preview. Confirm the current preview to create a separate position."
        )
    }
}


def _branch_settings(session: Session, account: Account, branch_id: UUID) -> dict:
    lock_inventory(session, account.organization_id)
    require_branch(session, account, branch_id, action="configure")
    return {"organization_id": account.organization_id, "branch_id": branch_id}


@router.get("/categories")
def list_categories(
    account: CurrentAccount, session: DatabaseSession, state: ArchiveFilter = "active"
) -> list[CategoryView]:
    require_catalog(session, account)
    return [
        CategoryView.model_validate(item)
        for item in catalog.categories(session, account.organization_id, state)
    ]


@router.post("/categories", status_code=201)
def add_category(
    payload: NameInput, account: OwnerAccount, session: DatabaseSession
) -> CategoryView:
    item = catalog.create_category(
        session, organization_id=account.organization_id, name=payload.name
    )
    session.commit()
    return CategoryView.model_validate(item)


@router.put("/categories/{category_id}")
def rename_category(
    category_id: UUID,
    payload: NameInput,
    account: OwnerAccount,
    session: DatabaseSession,
) -> CategoryView:
    item = catalog.rename_category(
        session,
        organization_id=account.organization_id,
        category_id=category_id,
        name=payload.name,
    )
    session.commit()
    return CategoryView.model_validate(item)


@router.post("/categories/{category_id}/archive")
def archive_category(
    category_id: UUID, account: OwnerAccount, session: DatabaseSession
) -> CategoryView:
    item = catalog.archive_category(
        session, organization_id=account.organization_id, category_id=category_id
    )
    session.commit()
    return CategoryView.model_validate(item)


@router.get("/products")
def products(
    account: CurrentAccount,
    session: DatabaseSession,
    category_id: UUID | None = None,
    purpose: Annotated[
        Purpose | None,
        Query(description="sale or work includes positions with purpose both"),
    ] = None,
    state: ArchiveFilter = "active",
    q: Annotated[str | None, Query(max_length=160)] = None,
    sort: CatalogSort = "name",
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> ProductPage:
    require_catalog(session, account)
    return catalog.list_products(
        session,
        organization_id=account.organization_id,
        category_id=category_id,
        purpose=purpose,
        state=state,
        query=q,
        sort=sort,
        limit=limit,
        offset=offset,
    )


@router.post("/products/duplicate-preview")
def duplicates(
    payload: ProductCreate,
    account: CurrentAccount,
    session: DatabaseSession,
    product_id: UUID | None = None,
) -> DuplicatePreview:
    require_catalog(
        session, account, action="configure" if product_id else "create_product"
    )
    if product_id is not None:
        catalog.get_product(
            session, organization_id=account.organization_id, product_id=product_id
        )
    return catalog.preview_duplicates(
        session,
        organization_id=account.organization_id,
        product=payload,
        exclude_id=product_id,
    )


@router.post("/products", status_code=201, responses=_DUPLICATE_RESPONSE)
def create_product(
    payload: ProductCreate, account: CurrentAccount, session: DatabaseSession
) -> ProductView:
    lock_inventory(session, account.organization_id)
    require_catalog(session, account, action="create_product")
    if account.role != Role.OWNER and MANAGED_PRODUCT_FIELDS & payload.model_fields_set:
        raise APIError(403, "inventory_forbidden", "недостаточно складских полномочий")
    item = catalog.create_product(
        session, organization_id=account.organization_id, product=payload
    )
    session.commit()
    return ProductView.model_validate(item)


@router.get("/products/{product_id}")
def product(
    product_id: UUID, account: CurrentAccount, session: DatabaseSession
) -> ProductView:
    require_catalog(session, account)
    item = catalog.get_product(
        session, organization_id=account.organization_id, product_id=product_id
    )
    return ProductView.model_validate(item)


@router.put("/products/{product_id}", responses=_DUPLICATE_RESPONSE)
def update_product(
    product_id: UUID,
    payload: ProductCreate,
    account: OwnerAccount,
    session: DatabaseSession,
) -> ProductView:
    item = catalog.update_product(
        session,
        organization_id=account.organization_id,
        product_id=product_id,
        product=payload,
    )
    session.commit()
    return ProductView.model_validate(item)


@router.post("/products/{product_id}/archive")
def archive_product(
    product_id: UUID, account: OwnerAccount, session: DatabaseSession
) -> ProductView:
    item = catalog.archive_product(
        session, organization_id=account.organization_id, product_id=product_id
    )
    session.commit()
    return ProductView.model_validate(item)


@router.get("/branches/{branch_id}/locations")
def list_locations(
    branch_id: UUID,
    account: CurrentAccount,
    session: DatabaseSession,
    state: ArchiveFilter = "active",
    kind: LocationKind | None = None,
) -> list[LocationView]:
    require_branch(session, account, branch_id)
    return [
        LocationView.model_validate(location)
        for location in configuration.list_locations(
            session,
            organization_id=account.organization_id,
            branch_id=branch_id,
            state=state,
            kind=kind,
        )
    ]


@router.post("/branches/{branch_id}/locations", status_code=201)
def add_location(
    branch_id: UUID,
    payload: LocationCreate,
    account: OwnerAccount,
    session: DatabaseSession,
) -> LocationView:
    scope = _branch_settings(session, account, branch_id)
    location = configuration.create_location(
        session, **scope, kind=payload.kind, name=payload.name
    )
    session.commit()
    return LocationView.model_validate(location)


@router.put("/branches/{branch_id}/locations/defaults")
def default_locations(
    branch_id: UUID, account: OwnerAccount, session: DatabaseSession
) -> list[LocationView]:
    scope = _branch_settings(session, account, branch_id)
    locations = configuration.ensure_default_locations(session, **scope)
    session.commit()
    return [LocationView.model_validate(location) for location in locations]


@router.put("/branches/{branch_id}/locations/{location_id}")
def rename_location(
    branch_id: UUID,
    location_id: UUID,
    payload: NameInput,
    account: OwnerAccount,
    session: DatabaseSession,
) -> LocationView:
    scope = _branch_settings(session, account, branch_id)
    location = configuration.rename_location(
        session, **scope, location_id=location_id, name=payload.name
    )
    session.commit()
    return LocationView.model_validate(location)


@router.post("/branches/{branch_id}/locations/{location_id}/archive")
def archive_location(
    branch_id: UUID, location_id: UUID, account: OwnerAccount, session: DatabaseSession
) -> LocationView:
    scope = _branch_settings(session, account, branch_id)
    location = configuration.archive_location(session, **scope, location_id=location_id)
    session.commit()
    return LocationView.model_validate(location)


@router.get("/branches/{branch_id}/employees/{employee_id}/chair-preference")
def chair_preference(
    branch_id: UUID,
    employee_id: UUID,
    account: CurrentAccount,
    session: DatabaseSession,
) -> ChairPreferenceView:
    require_branch(session, account, branch_id)
    if account.role == Role.MASTER and account.employee_id != employee_id:
        raise APIError(403, "inventory_forbidden", "недостаточно складских полномочий")
    location_id = configuration.chair_preference(
        session,
        organization_id=account.organization_id,
        branch_id=branch_id,
        employee_id=employee_id,
    )
    return ChairPreferenceView(
        branch_id=branch_id, employee_id=employee_id, location_id=location_id
    )


@router.put("/branches/{branch_id}/employees/{employee_id}/chair-preference")
def set_chair_preference(
    branch_id: UUID,
    employee_id: UUID,
    payload: ChairPreferenceInput,
    account: OwnerAccount,
    session: DatabaseSession,
) -> ChairPreferenceView:
    scope = _branch_settings(session, account, branch_id)
    configuration.set_chair_preference(
        session, **scope, employee_id=employee_id, location_id=payload.location_id
    )
    session.commit()
    return ChairPreferenceView(
        branch_id=branch_id, employee_id=employee_id, location_id=payload.location_id
    )


@router.get("/branches/{branch_id}/settings")
def branch_settings(
    branch_id: UUID, account: CurrentAccount, session: DatabaseSession
) -> BranchSettingsView:
    require_branch(session, account, branch_id)
    settings = session.get(
        InventoryBranchSettings, (account.organization_id, branch_id)
    )
    return BranchSettingsView(
        branch_id=branch_id,
        recent_restock_minutes=settings.recent_restock_minutes if settings else None,
    )


@router.put("/branches/{branch_id}/settings")
def set_branch_settings(
    branch_id: UUID,
    payload: BranchSettingsInput,
    account: OwnerAccount,
    session: DatabaseSession,
) -> BranchSettingsView:
    scope = _branch_settings(session, account, branch_id)
    settings = configuration.put_branch_settings(
        session, **scope, recent_restock_minutes=payload.recent_restock_minutes
    )
    session.commit()
    return BranchSettingsView(
        branch_id=branch_id, recent_restock_minutes=settings.recent_restock_minutes
    )


@router.get("/branches/{branch_id}/stock-policies/{product_id}")
def stock_policy(
    branch_id: UUID, product_id: UUID, account: CurrentAccount, session: DatabaseSession
) -> StockPolicyView:
    require_branch(session, account, branch_id)
    catalog.get_product(
        session, organization_id=account.organization_id, product_id=product_id
    )
    policy = session.get(
        InventoryStockPolicy, (account.organization_id, branch_id, product_id)
    )
    return StockPolicyView(
        branch_id=branch_id,
        product_id=product_id,
        minimum_quantity=policy.minimum_quantity if policy else None,
        target_quantity=policy.target_quantity if policy else None,
    )


@router.put("/branches/{branch_id}/stock-policies/{product_id}")
def set_stock_policy(
    branch_id: UUID,
    product_id: UUID,
    payload: StockPolicyInput,
    account: OwnerAccount,
    session: DatabaseSession,
) -> StockPolicyView:
    scope = _branch_settings(session, account, branch_id)
    policy = configuration.put_stock_policy(
        session, **scope, product_id=product_id, **payload.model_dump()
    )
    session.commit()
    return StockPolicyView(
        branch_id=branch_id,
        product_id=product_id,
        minimum_quantity=policy.minimum_quantity,
        target_quantity=policy.target_quantity,
    )


@router.get("/branches/{branch_id}/admin-grants/{account_id}")
def admin_grants(
    branch_id: UUID, account_id: UUID, account: OwnerAccount, session: DatabaseSession
) -> AdminGrantsView:
    require_branch(session, account, branch_id)
    rows = configuration.admin_grants(
        session,
        organization_id=account.organization_id,
        branch_id=branch_id,
        account_id=account_id,
    )
    return AdminGrantsView(
        branch_id=branch_id,
        account_id=account_id,
        capabilities=[row.capability for row in rows],
    )


@router.put("/branches/{branch_id}/admin-grants/{account_id}")
def set_admin_grants(
    branch_id: UUID,
    account_id: UUID,
    payload: AdminGrantsInput,
    account: OwnerAccount,
    session: DatabaseSession,
) -> AdminGrantsView:
    scope = _branch_settings(session, account, branch_id)
    capabilities = configuration.set_admin_grants(
        session, **scope, account_id=account_id, capabilities=payload.capabilities
    )
    session.commit()
    return AdminGrantsView(
        branch_id=branch_id, account_id=account_id, capabilities=capabilities
    )
