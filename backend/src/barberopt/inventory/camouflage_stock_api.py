from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import AwareDatetime
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from barberopt.auth.dependencies import CurrentAccount
from barberopt.auth.models import Role
from barberopt.db import DatabaseSession
from barberopt.errors import APIError
from barberopt.inventory.access import lock_inventory, require_branch
from barberopt.inventory.camouflage_stock import (
    change_camouflage_package,
    get_camouflage_package,
    post_camouflage_opening,
    preview_camouflage_opening,
    read_camouflage_stock,
    reconcile_camouflage_legacy,
)
from barberopt.inventory.camouflage_stock_models import (
    CamouflagePackage,
    CamouflageVolumeEvent,
)
from barberopt.inventory.camouflage_stock_schemas import (
    CamouflageLegacyReconciliation,
    CamouflageOpeningPreview,
    CamouflageOperationView,
    CamouflagePackageView,
    CamouflageStockView,
    CamouflageVolumeView,
    CorrectCamouflageVolume,
    OpenCamouflage,
    PostCamouflageOpening,
    ReportCamouflageEmpty,
)
from barberopt.inventory.ledger import posted_operation_view
from barberopt.inventory.models import InventoryOperation, InventoryProduct
from barberopt.inventory.operations_api import mutation_header
from barberopt.inventory.operations_schemas import InventoryError

router = APIRouter(
    prefix="/inventory/camouflage",
    tags=["склад камуфляжа"],
    responses={
        401: {"model": InventoryError, "description": "требуется вход"},
        403: {"model": InventoryError, "description": "филиал или операция недоступны"},
        404: {
            "model": InventoryError,
            "description": "материал или упаковка недоступны",
        },
        409: {
            "model": InventoryError,
            "description": "состояние запаса требует проверки",
        },
        422: {"model": InventoryError, "description": "проверьте параметры операции"},
        503: {"model": InventoryError, "description": "склад временно недоступен"},
    },
)
Offset = Annotated[int, Query(ge=0)]
Limit = Annotated[int, Query(ge=1, le=200)]


@router.get("/stock", summary="закрытые и открытые упаковки камуфляжа")
def stock(
    account: CurrentAccount,
    session: DatabaseSession,
    branch_id: UUID,
    product_id: UUID | None = None,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[CamouflageStockView]:
    lock_inventory(session, account.organization_id)
    require_branch(session, account, branch_id)
    if product_id is not None:
        products = [product_id]
    else:
        products = session.scalars(
            select(InventoryProduct.id)
            .where(
                InventoryProduct.organization_id == account.organization_id,
                InventoryProduct.camouflage_system.is_not(None),
                InventoryProduct.archived_at.is_(None),
            )
            .order_by(InventoryProduct.normalized_name, InventoryProduct.id)
            .offset(offset)
            .limit(limit)
        ).all()

    views = []
    for identifier in products:
        state = read_camouflage_stock(
            session, account, branch_id=branch_id, product_id=identifier
        )
        views.append(
            CamouflageStockView(
                branch_id=branch_id,
                product_id=identifier,
                product_name=state.product.name,
                system=state.product.camouflage_system,
                component=state.product.camouflage_component,
                capacity_ml=state.product.container_capacity_ml,
                closed_location_id=state.warehouse.id,
                common_location_id=state.common.id,
                closed_packages=state.closed_packages,
                open_packages=state.open_packages,
                work_version=state.work_version,
                volume_verified=state.verified,
                remaining_ml=sum(p.remaining_ml for p in state.packages)
                if state.verified
                else None,
                available_ml=state.available_ml,
                packages=[
                    CamouflagePackageView.model_validate(p) for p in state.packages
                ],
            )
        )
    return views


def _volume_rows(organization_id: UUID):
    event, package, operation = (
        CamouflageVolumeEvent,
        CamouflagePackage,
        InventoryOperation,
    )
    return (
        select(
            event.operation_id,
            event.position,
            package.branch_id,
            package.product_id,
            package.location_id,
            event.package_id,
            package.capacity_ml,
            event.action,
            event.delta_ml,
            event.remaining_before_ml,
            event.remaining_after_ml,
            operation.actor_account_id,
            operation.actor_employee_id,
            operation.occurred_at,
            operation.reason,
        )
        .select_from(event)
        .join(
            package,
            and_(
                package.organization_id == event.organization_id,
                package.id == event.package_id,
            ),
        )
        .join(
            operation,
            and_(
                operation.organization_id == event.organization_id,
                operation.id == event.operation_id,
            ),
        )
        .where(event.organization_id == organization_id)
    )


@router.get("/history", summary="история содержимого упаковок")
def history(
    account: CurrentAccount,
    session: DatabaseSession,
    branch_id: UUID,
    product_id: UUID | None = None,
    package_id: UUID | None = None,
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
    offset: Offset = 0,
    limit: Limit = 100,
) -> list[CamouflageVolumeView]:
    require_branch(session, account, branch_id)
    if since is not None and until is not None and since >= until:
        raise APIError(
            422, "invalid_period", "начало должно предшествовать концу периода"
        )
    event, package, operation = (
        CamouflageVolumeEvent,
        CamouflagePackage,
        InventoryOperation,
    )
    stmt = _volume_rows(account.organization_id).where(package.branch_id == branch_id)
    if account.role == Role.MASTER:
        stmt = stmt.where(operation.actor_account_id == account.id)
    if product_id is not None:
        stmt = stmt.where(package.product_id == product_id)
    if package_id is not None:
        stmt = stmt.where(event.package_id == package_id)
    if since is not None:
        stmt = stmt.where(operation.occurred_at >= since)
    if until is not None:
        stmt = stmt.where(operation.occurred_at < until)
    rows = session.execute(
        stmt.order_by(operation.occurred_at.desc(), event.operation_id, event.position)
        .offset(offset)
        .limit(limit)
    ).mappings()
    return [CamouflageVolumeView.model_validate(row) for row in rows]


def _commit_stock_operation(
    session: Session, operation: InventoryOperation
) -> CamouflageOperationView:
    rows = session.execute(
        _volume_rows(operation.organization_id)
        .where(CamouflageVolumeEvent.operation_id == operation.id)
        .order_by(CamouflageVolumeEvent.position)
    ).mappings()
    view = CamouflageOperationView(
        operation=posted_operation_view(session, operation),
        volume_events=[CamouflageVolumeView.model_validate(row) for row in rows],
    )
    session.commit()
    return view


@router.post(
    "/openings/preview",
    summary="предпросмотр открытия упаковок",
    openapi_extra=mutation_header,
)
def opening_preview(
    request: OpenCamouflage, account: CurrentAccount, session: DatabaseSession
) -> CamouflageOpeningPreview:
    return preview_camouflage_opening(session, account, request)


@router.post(
    "/openings", summary="подтвердить открытие упаковок", openapi_extra=mutation_header
)
def opening(
    request: PostCamouflageOpening, account: CurrentAccount, session: DatabaseSession
) -> CamouflageOperationView:
    return _commit_stock_operation(
        session, post_camouflage_opening(session, account, request)
    )


@router.post(
    "/legacy-reconciliation",
    summary="начальная сверка открытых упаковок",
    openapi_extra=mutation_header,
)
def legacy(
    request: CamouflageLegacyReconciliation,
    account: CurrentAccount,
    session: DatabaseSession,
) -> CamouflageOperationView:
    return _commit_stock_operation(
        session, reconcile_camouflage_legacy(session, account, request)
    )


@router.get(
    "/packages/{package_id}", summary="состояние открытой или закрытой упаковки"
)
def package(
    package_id: UUID, account: CurrentAccount, session: DatabaseSession
) -> CamouflagePackageView:
    return CamouflagePackageView.model_validate(
        get_camouflage_package(session, account, package_id)
    )


@router.post(
    "/packages/{package_id}/correction",
    summary="уточнить измеренный остаток упаковки",
    openapi_extra=mutation_header,
)
def correction(
    package_id: UUID,
    request: CorrectCamouflageVolume,
    account: CurrentAccount,
    session: DatabaseSession,
) -> CamouflageOperationView:
    return _commit_stock_operation(
        session,
        change_camouflage_package(
            session, account, package_id=package_id, request=request
        ),
    )


@router.post(
    "/packages/{package_id}/report-empty",
    summary="сообщить о физически закончившейся упаковке",
    openapi_extra=mutation_header,
)
def report_empty(
    package_id: UUID,
    request: ReportCamouflageEmpty,
    account: CurrentAccount,
    session: DatabaseSession,
) -> CamouflageOperationView:
    return _commit_stock_operation(
        session,
        change_camouflage_package(
            session, account, package_id=package_id, request=request
        ),
    )
