"""Explicit classification of a scoped CRM service, without automatic stock writes."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from barberopt.auth.models import Account
from barberopt.errors import APIError
from barberopt.integrations.dikidi_control.models import DikidiConnection
from barberopt.integrations.dikidi_data.models import DikidiProfile, DikidiVisit
from barberopt.integrations.dikidi_data.sync import scoped_source
from barberopt.inventory.access import lock_inventory
from barberopt.inventory.camouflage_procedure_models import (
    InventoryCamouflageServiceMap,
)
from barberopt.inventory.camouflage_procedure_schemas import (
    DikidiMappingInput,
    DikidiMappingView,
    DikidiProcedureView,
    ProcedureInput,
)
from barberopt.inventory.camouflage_rules import require_camouflage_owner


@dataclass(frozen=True, slots=True)
class ScopedProcedureLink:
    source_id: UUID
    external: DikidiProcedureView


def _connection(
    session: Session, account: Account, connection_id: UUID
) -> DikidiConnection:
    connection = session.scalar(
        select(DikidiConnection).where(
            DikidiConnection.id == connection_id,
            DikidiConnection.organization_id == account.organization_id,
        )
    )
    if connection is None:
        raise APIError(
            404, "camouflage_connection_unavailable", "подключение DIKIDI недоступно"
        )
    return connection


def _mapping_view(
    connection: DikidiConnection, mapping: InventoryCamouflageServiceMap
) -> DikidiMappingView:
    return DikidiMappingView(
        connection_id=connection.id,
        branch_id=connection.branch_id,
        project_id=connection.project_id,
        external_service_id=mapping.external_service_id,
        system=mapping.system,
        procedure_kind=mapping.procedure_kind,
        enabled=mapping.enabled,
        updated_at=mapping.updated_at,
    )


def put_mapping(
    session: Session, account: Account, request: DikidiMappingInput
) -> DikidiMappingView:
    require_camouflage_owner(account)
    lock_inventory(session, account.organization_id)
    connection = _connection(session, account, request.connection_id)
    mapping = session.get(
        InventoryCamouflageServiceMap,
        (connection.id, connection.project_id, request.external_service_id),
    )
    if request.enabled:
        source = scoped_source(
            session,
            account.organization_id,
            connection.branch_id,
            connection.project_id,
        )
        if (
            source is None
            or session.get(
                DikidiProfile, (source.id, "service", request.external_service_id)
            )
            is None
        ):
            raise APIError(
                404,
                "camouflage_service_unavailable",
                "услуга с этим идентификатором отсутствует в каталоге проекта",
            )
    elif mapping is None:
        raise APIError(
            404, "camouflage_mapping_unavailable", "привязка услуги отсутствует"
        )

    if mapping is None:
        mapping = InventoryCamouflageServiceMap(
            connection_id=connection.id,
            project_id=connection.project_id,
            external_service_id=request.external_service_id,
        )
        session.add(mapping)
    mapping.system = request.system
    mapping.procedure_kind = request.procedure_kind
    mapping.enabled = request.enabled
    mapping.changed_by_account_id = account.id
    mapping.updated_at = datetime.now(UTC)
    session.flush()
    return _mapping_view(connection, mapping)


def list_mappings(
    session: Session,
    account: Account,
    connection_id: UUID,
    *,
    offset: int,
    limit: int,
) -> list[DikidiMappingView]:
    require_camouflage_owner(account)
    connection = _connection(session, account, connection_id)
    table = InventoryCamouflageServiceMap
    mappings = session.scalars(
        select(table)
        .where(
            table.connection_id == connection.id,
            table.project_id == connection.project_id,
        )
        .order_by(table.external_service_id)
        .offset(offset)
        .limit(limit)
    )
    return [_mapping_view(connection, row) for row in mappings]


def resolve_link(
    session: Session,
    account: Account,
    employee_id: UUID,
    procedure: ProcedureInput,
    *,
    lock_visit: bool = False,
) -> ScopedProcedureLink | None:
    link = procedure.dikidi
    if link is None:
        return None
    connection = _connection(session, account, link.connection_id)
    if connection.branch_id != procedure.branch_id:
        raise APIError(403, "branch_unavailable", "филиал недоступен")
    mapping = session.get(
        InventoryCamouflageServiceMap,
        (connection.id, connection.project_id, link.external_service_id),
    )
    if (
        mapping is None
        or not mapping.enabled
        or (
            mapping.system != procedure.system
            or mapping.procedure_kind != procedure.procedure_kind
        )
    ):
        raise APIError(
            409,
            "camouflage_mapping_required",
            "для услуги нужна однозначная привязка к системе и виду камуфляжа",
        )
    source = scoped_source(
        session, account.organization_id, procedure.branch_id, connection.project_id
    )
    if source is None:
        raise APIError(404, "camouflage_visit_unavailable", "визит DIKIDI недоступен")

    visit_query = select(DikidiVisit).where(
        DikidiVisit.source_id == source.id,
        DikidiVisit.external_id == link.external_visit_id,
        DikidiVisit.organization_id == account.organization_id,
        DikidiVisit.branch_id == procedure.branch_id,
        DikidiVisit.employee_id == employee_id,
    )
    if lock_visit:
        visit_query = visit_query.with_for_update(read=True)
    visit = session.scalar(visit_query)
    if visit is None:
        raise APIError(404, "camouflage_visit_unavailable", "визит DIKIDI недоступен")
    if visit.status in {"cancelled", "no_show", "removed"}:
        raise APIError(
            409, "camouflage_visit_conflict", "статус записи DIKIDI требует сверки"
        )
    if not any(
        row.get("external_id") == link.external_service_id for row in visit.services
    ):
        raise APIError(
            409,
            "camouflage_line_unavailable",
            "услуга отсутствует в сохранённом составе визита",
        )
    return ScopedProcedureLink(
        source_id=source.id,
        external=DikidiProcedureView(
            **link.model_dump(),
            project_id=connection.project_id,
            visit_revision=visit.revision,
        ),
    )
