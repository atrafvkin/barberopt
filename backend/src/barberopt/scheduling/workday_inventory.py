"""Use the existing inventory journal and camouflage engine inside a workday."""

from datetime import UTC, datetime
from hashlib import sha256
from hmac import compare_digest
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, Role
from barberopt.errors import APIError
from barberopt.inventory.access import lock_inventory
from barberopt.inventory.camouflage_procedure_models import (
    InventoryCamouflagePosting,
    InventoryCamouflageProcedure,
)
from barberopt.inventory.camouflage_procedure_schemas import (
    ProcedureConfirmation,
    ProcedureInput,
    ProcedurePreview,
    ProcedureView,
)
from barberopt.inventory.camouflage_procedures import (
    confirm_procedure,
    preview_procedure,
    procedure_view,
)
from barberopt.inventory.ledger import (
    _json,
    _operation_digest,
    _replay,
    post_operation,
    preview_operation,
)
from barberopt.inventory.models import (
    InventoryMovement,
    InventoryOperation,
    InventoryProduct,
)
from barberopt.inventory.operations_schemas import OperationPreview, PostOperation, Sale
from barberopt.scheduling.workday_access import get_workday
from barberopt.scheduling.workday_inventory_models import (
    WorkdayCamouflageLink,
    WorkdaySaleLink,
    WorkdaySaleShortage,
)
from barberopt.scheduling.workday_inventory_schemas import (
    SaleSource,
    WorkdaySaleConfirmation,
    WorkdaySaleFact,
    WorkdaySaleInput,
    WorkdaySaleResolution,
    WorkdaySaleShortageInput,
    WorkdayStockSnapshot,
)
from barberopt.scheduling.workday_models import Workday


def _digest(*parts: object) -> str:
    return sha256(_json(parts)).hexdigest()


def _has_report(session: Session, day: Workday) -> bool:
    # The report service also reads this module's inventory snapshot.
    from barberopt.scheduling.report_models import WorkdayReportVersion

    return (
        session.scalar(
            select(WorkdayReportVersion.id)
            .where(
                WorkdayReportVersion.organization_id == day.organization_id,
                WorkdayReportVersion.workday_id == day.id,
            )
            .limit(1)
        )
        is not None
    )


def _require_mutable(session: Session, day: Workday) -> None:
    if _has_report(session, day):
        raise APIError(
            409,
            "workday_report_immutable",
            "для изменения сохранённого отчёта нужна новая версия",
        )


def _master_day(session: Session, account: Account, day_id: UUID) -> Workday:
    lock_inventory(session, account.organization_id)
    day = get_workday(session, account, day_id)
    if account.role != Role.MASTER or account.employee_id != day.employee_id:
        raise APIError(
            403, "workday_inventory_forbidden", "операция доступна мастеру этой смены"
        )
    return day


def _match_day(day: Workday, branch: UUID, occurred_at: datetime | None) -> None:
    if branch != day.branch_id:
        raise APIError(422, "workday_inventory_branch", "выберите филиал этой смены")
    last = day.ended_at or datetime.now(UTC)
    if occurred_at is not None and not day.checked_in_at <= occurred_at <= last:
        raise APIError(
            422, "workday_inventory_time", "укажите время в пределах фактической смены"
        )


def _current_day(
    session: Session, account: Account, branch_id: UUID, occurred_at: datetime
) -> Workday | None:
    if account.role != Role.MASTER or account.employee_id is None:
        return None
    days = session.scalars(
        select(Workday)
        .where(
            Workday.organization_id == account.organization_id,
            Workday.employee_id == account.employee_id,
            Workday.branch_id == branch_id,
            Workday.checked_in_at <= occurred_at,
            Workday.ended_at.is_(None),
        )
        .limit(2)
    ).all()
    return days[0] if len(days) == 1 and not _has_report(session, days[0]) else None


def _conflict() -> APIError:
    return APIError(
        409, "inventory_idempotency_conflict", "ключ операции уже использован"
    )


def _sale_link(
    session: Session, day: Workday, operation_id: UUID
) -> WorkdaySaleLink | None:
    return session.scalar(
        select(WorkdaySaleLink).where(
            WorkdaySaleLink.organization_id == day.organization_id,
            WorkdaySaleLink.operation_id == operation_id,
        )
    )


def _link_sale(
    session: Session,
    account: Account,
    day: Workday,
    operation: InventoryOperation,
    *,
    source: SaleSource,
    occurred_at: datetime | None,
    shortage_id: UUID | None = None,
) -> WorkdaySaleLink:
    link = WorkdaySaleLink(
        organization_id=day.organization_id,
        workday_id=day.id,
        branch_id=day.branch_id,
        employee_id=day.employee_id,
        operation_id=operation.id,
        actor_account_id=account.id,
        source=source,
        occurred_at=occurred_at,
        shortage_id=shortage_id,
    )
    session.add(link)
    session.flush()
    return link


def _shortage_by_key(
    session: Session, organization_id: UUID, key: str
) -> WorkdaySaleShortage | None:
    return session.scalar(
        select(WorkdaySaleShortage).where(
            WorkdaySaleShortage.organization_id == organization_id,
            WorkdaySaleShortage.idempotency_key == key,
        )
    )


def prepare_native_sale(session: Session, account: Account, key: str) -> None:
    """Reserve shortage keys across both entry points when posting a sale."""
    lock_inventory(session, account.organization_id)
    if _shortage_by_key(session, account.organization_id, key) is not None:
        raise _conflict()


def link_current_sale(
    session: Session, account: Account, operation: InventoryOperation
) -> None:
    if (
        operation.kind != "sale"
        or operation.seller_employee_id != account.employee_id
        or operation.seller_branch_id is None
        or session.get(WorkdaySaleLink, operation.id) is not None
    ):
        return
    day = _current_day(
        session, account, operation.seller_branch_id, operation.occurred_at
    )
    if day is not None:
        _link_sale(
            session,
            account,
            day,
            operation,
            source="automatic",
            occurred_at=operation.occurred_at,
        )


def _bound_token(day: Workday, raw: str, *parts: object) -> str:
    return _digest("workday-inventory-v1", day.id, raw, *parts)


def _require_token(provided: str, expected: str) -> None:
    if not compare_digest(provided, expected):
        raise APIError(409, "inventory_stale_preview", "обновите предпросмотр")


def preview_workday_sale(
    session: Session, account: Account, day_id: UUID, request: WorkdaySaleInput
) -> OperationPreview:
    day = _master_day(session, account, day_id)
    _match_day(day, request.sale.branch_id, request.occurred_at)
    _require_mutable(session, day)
    stock = preview_operation(session, account, request.sale)
    return stock.model_copy(
        update={
            "preview_token": _bound_token(
                day, stock.preview_token, "sale", request.occurred_at
            ),
        }
    )


def _sale_movement(
    session: Session, operation: InventoryOperation
) -> InventoryMovement:
    return session.scalars(
        select(InventoryMovement).where(
            InventoryMovement.organization_id == operation.organization_id,
            InventoryMovement.operation_id == operation.id,
            InventoryMovement.part == "sale",
        )
    ).one()


def _sale_fact(
    operation: InventoryOperation,
    movement: InventoryMovement,
    link: WorkdaySaleLink | None = None,
) -> WorkdaySaleFact:
    return WorkdaySaleFact(
        id=operation.id,
        operation_id=operation.id,
        branch_id=operation.seller_branch_id,
        employee_id=operation.seller_employee_id,
        actor_account_id=operation.actor_account_id,
        product_id=movement.product_id,
        quantity=-movement.quantity_delta,
        gross_kopecks=operation.actual_sale_total_kopecks,
        suggested_unit_price_kopecks=operation.suggested_unit_price_kopecks,
        occurred_at=link.occurred_at if link is not None else operation.occurred_at,
        recorded_at=operation.occurred_at,
        source=link.source if link is not None else "unlinked",
        status="posted",
    )


def _shortage_fact(
    row: WorkdaySaleShortage, link: WorkdaySaleLink | None = None
) -> WorkdaySaleFact:
    return WorkdaySaleFact(
        id=row.id,
        operation_id=link.operation_id if link is not None else None,
        branch_id=row.branch_id,
        employee_id=row.employee_id,
        actor_account_id=row.actor_account_id,
        product_id=row.product_id,
        quantity=row.quantity,
        gross_kopecks=row.gross_kopecks,
        suggested_unit_price_kopecks=row.suggested_unit_price_kopecks,
        occurred_at=row.occurred_at,
        recorded_at=row.recorded_at,
        source="reconciled" if link is not None else "reported",
        status="posted" if link is not None else "reconciliation_required",
    )


def _resolution(session: Session, row: WorkdaySaleShortage) -> WorkdaySaleLink | None:
    return session.scalar(
        select(WorkdaySaleLink).where(
            WorkdaySaleLink.organization_id == row.organization_id,
            WorkdaySaleLink.shortage_id == row.id,
        )
    )


def _linked_fact(
    session: Session, operation: InventoryOperation, link: WorkdaySaleLink
) -> WorkdaySaleFact:
    if link.shortage_id is not None:
        shortage = session.get(WorkdaySaleShortage, link.shortage_id)
        return _shortage_fact(shortage, link)
    return _sale_fact(operation, _sale_movement(session, operation), link)


def _stock_before_post(
    session: Session, account: Account, sale: Sale
) -> OperationPreview:
    try:
        return preview_operation(session, account, sale)
    except APIError as error:
        if error.code == "inventory_insufficient_stock":
            raise APIError(
                409, "inventory_stale_preview", "обновите предпросмотр"
            ) from None
        raise


def confirm_workday_sale(
    session: Session, account: Account, day_id: UUID, request: WorkdaySaleConfirmation
) -> WorkdaySaleFact:
    day = _master_day(session, account, day_id)
    _match_day(day, request.sale.branch_id, request.occurred_at)
    prepare_native_sale(session, account, request.key)
    existing = _replay(session, account, request.key, _operation_digest(request.sale))
    if existing is not None:
        link = _sale_link(session, day, existing.id)
        if link is None:
            raise APIError(
                409,
                "workday_attach_required",
                "проведённую продажу добавьте по её идентификатору",
            )
        if link.workday_id != day.id or (
            link.source == "reported" and link.occurred_at != request.occurred_at
        ):
            raise _conflict()
        return _linked_fact(session, existing, link)

    _require_mutable(session, day)
    stock = _stock_before_post(session, account, request.sale)
    _require_token(
        request.preview_token,
        _bound_token(day, stock.preview_token, "sale", request.occurred_at),
    )
    operation = post_operation(
        session,
        account,
        PostOperation(
            operation=request.sale, key=request.key, preview_token=stock.preview_token
        ),
    )
    link = _link_sale(
        session,
        account,
        day,
        operation,
        source="reported",
        occurred_at=request.occurred_at,
    )
    return _linked_fact(session, operation, link)


def attach_workday_sale(
    session: Session, account: Account, day_id: UUID, operation_id: UUID
) -> WorkdaySaleFact:
    day = _master_day(session, account, day_id)
    operation = session.scalar(
        select(InventoryOperation).where(
            InventoryOperation.organization_id == day.organization_id,
            InventoryOperation.id == operation_id,
            InventoryOperation.kind == "sale",
            InventoryOperation.seller_branch_id == day.branch_id,
            InventoryOperation.seller_employee_id == day.employee_id,
        )
    )
    if operation is None:
        raise APIError(404, "workday_sale_unavailable", "продажа недоступна")
    link = _sale_link(session, day, operation.id)
    if link is not None:
        if link.workday_id != day.id:
            raise APIError(409, "workday_sale_linked", "продажа уже связана со сменой")
        return _linked_fact(session, operation, link)
    _match_day(day, operation.seller_branch_id, operation.occurred_at)
    _require_mutable(session, day)
    link = _link_sale(
        session,
        account,
        day,
        operation,
        source="attached",
        occurred_at=operation.occurred_at,
    )
    return _linked_fact(session, operation, link)


def report_sale_shortage(
    session: Session, account: Account, day_id: UUID, request: WorkdaySaleShortageInput
) -> WorkdaySaleFact:
    day = _master_day(session, account, day_id)
    sale = request.sale
    _match_day(day, sale.branch_id, request.occurred_at)
    digest = _digest(
        "workday-sale-shortage-v1", day.id, _operation_digest(sale), request.occurred_at
    )
    exists = _shortage_by_key(session, day.organization_id, request.key)
    if exists is not None:
        if exists.actor_account_id != account.id or not compare_digest(
            exists.request_digest, digest
        ):
            raise _conflict()
        return _shortage_fact(exists, _resolution(session, exists))
    if _replay(session, account, request.key, _operation_digest(sale)) is not None:
        raise _conflict()
    _require_mutable(session, day)

    try:
        preview_operation(session, account, sale)
    except APIError as error:
        if error.code != "inventory_insufficient_stock":
            raise
    else:
        raise APIError(
            409,
            "workday_sale_stock_available",
            "остатка достаточно для обычной продажи",
        )

    product = session.scalar(
        select(InventoryProduct).where(
            InventoryProduct.organization_id == day.organization_id,
            InventoryProduct.id == sale.product_id,
        )
    )
    row = WorkdaySaleShortage(
        organization_id=day.organization_id,
        workday_id=day.id,
        branch_id=day.branch_id,
        employee_id=day.employee_id,
        actor_account_id=account.id,
        product_id=sale.product_id,
        quantity=sale.quantity,
        gross_kopecks=sale.actual_sale_total_kopecks,
        suggested_unit_price_kopecks=product.retail_price_kopecks,
        occurred_at=request.occurred_at,
        comment=sale.comment,
        idempotency_key=request.key,
        request_digest=digest,
    )
    session.add(row)
    session.flush()
    return _shortage_fact(row)


def _shortage(session: Session, day: Workday, shortage_id: UUID) -> WorkdaySaleShortage:
    row = session.scalar(
        select(WorkdaySaleShortage).where(
            WorkdaySaleShortage.organization_id == day.organization_id,
            WorkdaySaleShortage.workday_id == day.id,
            WorkdaySaleShortage.id == shortage_id,
        )
    )
    if row is None:
        raise APIError(404, "workday_sale_unavailable", "продажа недоступна")
    return row


def _sale_from_shortage(row: WorkdaySaleShortage) -> Sale:
    return Sale(
        kind="sale",
        branch_id=row.branch_id,
        product_id=row.product_id,
        quantity=row.quantity,
        actual_sale_total_kopecks=row.gross_kopecks,
        comment=row.comment,
    )


def preview_sale_resolution(
    session: Session, account: Account, day_id: UUID, shortage_id: UUID
) -> OperationPreview:
    day = _master_day(session, account, day_id)
    row = _shortage(session, day, shortage_id)
    if _resolution(session, row) is not None:
        raise APIError(
            409, "workday_sale_already_reconciled", "продажа уже проведена на складе"
        )
    stock = preview_operation(session, account, _sale_from_shortage(row))
    return stock.model_copy(
        update={
            "preview_token": _bound_token(day, stock.preview_token, "shortage", row.id),
        }
    )


def resolve_sale_shortage(
    session: Session,
    account: Account,
    day_id: UUID,
    shortage_id: UUID,
    request: WorkdaySaleResolution,
) -> WorkdaySaleFact:
    day = _master_day(session, account, day_id)
    row = _shortage(session, day, shortage_id)
    sale = _sale_from_shortage(row)
    prepare_native_sale(session, account, request.key)
    prior = _replay(session, account, request.key, _operation_digest(sale))
    settled = _resolution(session, row)
    if prior is not None and (settled is None or settled.operation_id != prior.id):
        raise _conflict()
    if settled is not None:
        return _shortage_fact(row, settled)
    stock = _stock_before_post(session, account, sale)
    _require_token(
        request.preview_token,
        _bound_token(day, stock.preview_token, "shortage", row.id),
    )
    operation = post_operation(
        session,
        account,
        PostOperation(
            operation=sale, key=request.key, preview_token=stock.preview_token
        ),
    )
    link = _link_sale(
        session,
        account,
        day,
        operation,
        source="reconciled",
        occurred_at=row.occurred_at,
        shortage_id=row.id,
    )
    return _shortage_fact(row, link)


def _procedure_link(
    session: Session, day: Workday, procedure_id: UUID
) -> WorkdayCamouflageLink | None:
    return session.scalar(
        select(WorkdayCamouflageLink).where(
            WorkdayCamouflageLink.organization_id == day.organization_id,
            WorkdayCamouflageLink.procedure_id == procedure_id,
        )
    )


def _link_camouflage(
    session: Session, account: Account, day: Workday, procedure_id: UUID
) -> None:
    session.add(
        WorkdayCamouflageLink(
            organization_id=day.organization_id,
            workday_id=day.id,
            branch_id=day.branch_id,
            employee_id=day.employee_id,
            procedure_id=procedure_id,
            actor_account_id=account.id,
        )
    )
    session.flush()


def link_current_camouflage(
    session: Session, account: Account, view: ProcedureView
) -> None:
    if (
        view.employee_id != account.employee_id
        or session.get(WorkdayCamouflageLink, view.id) is not None
    ):
        return
    day = _current_day(session, account, view.branch_id, view.occurred_at)
    if day is not None:
        _link_camouflage(session, account, day, view.id)


def preview_workday_camouflage(
    session: Session, account: Account, day_id: UUID, procedure: ProcedureInput
) -> ProcedurePreview:
    day = _master_day(session, account, day_id)
    _match_day(day, procedure.branch_id, procedure.occurred_at)
    _require_mutable(session, day)
    prepared = preview_procedure(session, account, procedure)
    return prepared.model_copy(
        update={
            "preview_token": _bound_token(day, prepared.preview_token, "camouflage"),
        }
    )


def confirm_workday_camouflage(
    session: Session, account: Account, day_id: UUID, request: ProcedureConfirmation
) -> ProcedureView:
    day = _master_day(session, account, day_id)
    procedure = request.procedure
    _match_day(day, procedure.branch_id, procedure.occurred_at)
    existing = session.scalar(
        select(InventoryCamouflageProcedure).where(
            InventoryCamouflageProcedure.organization_id == day.organization_id,
            InventoryCamouflageProcedure.occurrence_id == procedure.occurrence_id,
        )
    )
    if existing is not None:
        # The original contract validates actor, occurrence, and payload on replay.
        view = confirm_procedure(session, account, request)
        link = _procedure_link(session, day, view.id)
        if link is not None:
            if link.workday_id != day.id:
                raise APIError(
                    409, "workday_camouflage_linked", "процедура уже связана со сменой"
                )
            return view
        _require_mutable(session, day)
    else:
        _require_mutable(session, day)
        prepared = preview_procedure(session, account, procedure)
        _require_token(
            request.preview_token,
            _bound_token(day, prepared.preview_token, "camouflage"),
        )
        view = confirm_procedure(
            session,
            account,
            request.model_copy(update={"preview_token": prepared.preview_token}),
        )
    _link_camouflage(session, account, day, view.id)
    return view


def _camouflage_rows(day: Workday):
    procedure, posting, link = (
        InventoryCamouflageProcedure,
        InventoryCamouflagePosting,
        WorkdayCamouflageLink,
    )
    return (
        select(procedure, posting)
        .outerjoin(
            posting,
            and_(
                posting.organization_id == procedure.organization_id,
                posting.procedure_id == procedure.id,
            ),
        )
        .outerjoin(
            link,
            and_(
                link.organization_id == procedure.organization_id,
                link.procedure_id == procedure.id,
            ),
        )
        .where(
            procedure.organization_id == day.organization_id,
            procedure.branch_id == day.branch_id,
            procedure.employee_id == day.employee_id,
        )
        .order_by(procedure.occurred_at, procedure.id)
    )


def attach_workday_camouflage(
    session: Session, account: Account, day_id: UUID, procedure_id: UUID
) -> ProcedureView:
    day = _master_day(session, account, day_id)
    match = session.execute(
        _camouflage_rows(day).where(InventoryCamouflageProcedure.id == procedure_id)
    ).one_or_none()
    if match is None:
        raise APIError(404, "workday_camouflage_unavailable", "процедура недоступна")
    row, posting = match
    link = _procedure_link(session, day, row.id)
    if link is not None:
        if link.workday_id != day.id:
            raise APIError(
                409, "workday_camouflage_linked", "процедура уже связана со сменой"
            )
        return procedure_view(row, posting)
    _match_day(day, row.branch_id, row.occurred_at)
    _require_mutable(session, day)
    _link_camouflage(session, account, day, row.id)
    return procedure_view(row, posting)


def _sale_rows(day: Workday):
    operation, movement, link = InventoryOperation, InventoryMovement, WorkdaySaleLink
    return (
        select(operation, movement, link)
        .join(
            movement,
            and_(
                movement.organization_id == operation.organization_id,
                movement.operation_id == operation.id,
                movement.part == "sale",
            ),
        )
        .outerjoin(
            link,
            and_(
                link.organization_id == operation.organization_id,
                link.operation_id == operation.id,
            ),
        )
        .where(
            operation.organization_id == day.organization_id,
            operation.kind == "sale",
            operation.seller_branch_id == day.branch_id,
            operation.seller_employee_id == day.employee_id,
        )
        .order_by(operation.occurred_at, operation.id)
    )


def workday_stock_snapshot(session: Session, workday: Workday) -> WorkdayStockSnapshot:
    """Read linked facts and explicitly scoped candidates after the caller has checked access."""
    day = workday
    sale, sale_link = InventoryOperation, WorkdaySaleLink
    procedure, procedure_link = InventoryCamouflageProcedure, WorkdayCamouflageLink
    stock = _sale_rows(day)
    camouflages = _camouflage_rows(day)
    until = day.ended_at or datetime.now(UTC)
    verified_sales = [
        _sale_fact(*row)
        for row in session.execute(
            stock.where(sale_link.workday_id == day.id, sale_link.shortage_id.is_(None))
        )
    ]
    shortage = WorkdaySaleShortage
    verified_sales.extend(
        _shortage_fact(*row)
        for row in session.execute(
            select(shortage, sale_link)
            .outerjoin(
                sale_link,
                and_(
                    sale_link.organization_id == shortage.organization_id,
                    sale_link.workday_id == shortage.workday_id,
                    sale_link.shortage_id == shortage.id,
                ),
            )
            .where(
                shortage.organization_id == day.organization_id,
                shortage.workday_id == day.id,
            )
        )
    )
    return WorkdayStockSnapshot(
        sales=sorted(
            verified_sales, key=lambda row: (row.occurred_at or row.recorded_at, row.id)
        ),
        camouflages=[
            procedure_view(*row)
            for row in session.execute(
                camouflages.where(procedure_link.workday_id == day.id)
            )
        ],
        sale_candidates=[
            _sale_fact(*row)
            for row in session.execute(
                stock.where(
                    sale_link.operation_id.is_(None),
                    sale.occurred_at.between(day.checked_in_at, until),
                )
            )
        ],
        camouflage_candidates=[
            procedure_view(*row)
            for row in session.execute(
                camouflages.where(
                    procedure_link.procedure_id.is_(None),
                    procedure.occurred_at.between(day.checked_in_at, until),
                )
            )
        ],
    )
