"""Combine explicit report choices with scoped observations and already recorded stock facts."""

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from barberopt.errors import APIError
from barberopt.inventory.camouflage_rules import calculate_reward
from barberopt.inventory.models import normalize_label
from barberopt.scheduling.report_dikidi import visit_key
from barberopt.scheduling.report_schemas import (
    ObservedService,
    PossibleServiceMatch,
    ReportCamouflage,
    ReportEdit,
    ReportSale,
    ReportService,
    ReportSourceSnapshot,
    ServiceDecision,
    WorkdayReportSnapshot,
)
from barberopt.scheduling.workday_inventory_schemas import WorkdayStockSnapshot

_NOT_PERFORMED = {"cancelled", "no_show", "removed"}


@dataclass(slots=True)
class ReportLines:
    services: list[ReportService]
    camouflages: list[ReportCamouflage]
    sales: list[ReportSale]
    excluded: list[UUID]
    missing: list[UUID]
    possible_matches: list[PossibleServiceMatch]


def _edit_error(message: str) -> APIError:
    return APIError(422, "workday_report_edit_invalid", message)


def _index[T](items: list[T], key: Callable[[T], UUID]) -> dict[UUID, T]:
    result = {key(item): item for item in items}
    if len(result) != len(items):
        raise _edit_error("позиция указана несколько раз")
    return result


def _stock_lines(
    stock: WorkdayStockSnapshot, base: WorkdayReportSnapshot | None, edit: ReportEdit
) -> tuple[dict[UUID, ReportCamouflage], list[ReportSale]]:
    camouflages = {}
    saved_camouflages = (
        _index(base.camouflages, lambda item: item.procedure.id) if base else {}
    )
    camouflage_edits = _index(edit.camouflage_details, lambda item: item.procedure_id)
    for procedure in stock.camouflages:
        prior = saved_camouflages.get(procedure.id)
        patch = camouflage_edits.pop(procedure.id, None)
        reward = procedure.reward
        amount_source = "inventory_procedure"
        if patch is not None and "service_price_kopecks" in patch.model_fields_set:
            if patch.service_price_kopecks != reward.service_price_kopecks:
                reward = calculate_reward(patch.service_price_kopecks, procedure.rule)
                amount_source = "report_confirmation"
        elif prior is not None and prior.amount_source == "report_confirmation":
            reward = prior.report_reward
            amount_source = prior.amount_source
        reference = procedure.dikidi
        client = (
            visit_key(
                reference.connection_id,
                reference.project_id,
                reference.external_visit_id,
            )
            if reference is not None
            else prior.client_id
            if prior is not None
            else None
        )
        if patch is not None and "client_id" in patch.model_fields_set:
            if reference is not None and patch.client_id != client:
                raise _edit_error("у связанного камуфляжа клиент задан визитом")
            client = patch.client_id
        camouflages[procedure.id] = ReportCamouflage(
            procedure=procedure,
            client_id=client,
            source_line_id=reference.line_id
            if reference is not None
            else prior.source_line_id
            if prior
            else None,
            report_reward=reward,
            amount_source=amount_source,
        )
    if camouflage_edits:
        raise _edit_error("процедура камуфляжа недоступна для этой смены")

    sales = []
    saved_sales = _index(base.sales, lambda item: item.fact.id) if base else {}
    sale_edits = _index(edit.sale_amounts, lambda item: item.sale_id)
    for sale in stock.sales:
        prior = saved_sales.get(sale.id)
        patch = sale_edits.pop(sale.id, None)
        if (
            patch is not None
            and sale.gross_kopecks is not None
            and patch.gross_kopecks != sale.gross_kopecks
        ):
            raise _edit_error(
                "подтверждённая сумма складской продажи сохраняется в истории"
            )
        if sale.gross_kopecks is not None:
            amount, amount_source = sale.gross_kopecks, "inventory_sale"
        elif patch is not None:
            amount, amount_source = patch.gross_kopecks, "report_confirmation"
        elif prior is not None:
            amount, amount_source = prior.gross_kopecks, prior.amount_source
        else:
            amount, amount_source = None, "unknown"
        sales.append(
            ReportSale(fact=sale, gross_kopecks=amount, amount_source=amount_source)
        )
    if sale_edits:
        raise _edit_error("продажа недоступна для этой смены")
    return camouflages, sales


def _matches(
    observed: ObservedService, confirmed: dict[UUID, ReportService]
) -> list[UUID]:
    return sorted(
        row.occurrence_id
        for row in confirmed.values()
        if row.origin == "manual"
        and row.matched_line_id is None
        and (
            normalize_label(row.name) == normalize_label(observed.name)
            # A different title or amount does not establish a separate haircut.
            or row.category == observed.category == "haircut"
            or (
                row.category == observed.category == "other"
                and row.gross_kopecks is not None
                and row.gross_kopecks == observed.performed_amount_kopecks
            )
        )
    )


def _ordinary_line(
    line: ObservedService,
    actor_id: UUID,
    decision: ServiceDecision | None = None,
    prior: ReportService | None = None,
) -> ReportService:
    if not line.reliable_slot or line.category == "camouflage":
        raise _edit_error("для этой услуги нужна отдельная фактическая запись")
    observed_quantity = line.quantity if prior is None else prior.quantity
    observed_price = (
        line.performed_amount_kopecks if prior is None else prior.gross_kopecks
    )
    if decision is not None:
        quantity = (
            decision.quantity if decision.quantity is not None else observed_quantity
        )
        price = (
            decision.gross_kopecks
            if "gross_kopecks" in decision.model_fields_set
            else observed_price
        )
        category = decision.category
    else:
        quantity, price, category = observed_quantity, observed_price, None
    if quantity is None:
        raise _edit_error("укажите фактическое количество услуг")
    if category is None:
        category = prior.category if prior is not None else line.category
    if (
        price is not None
        and quantity != observed_quantity
        and (decision is None or "gross_kopecks" not in decision.model_fields_set)
    ):
        raise _edit_error(
            "при изменении количества подтвердите общую стоимость позиции"
        )
    return ReportService(
        occurrence_id=line.id,
        client_id=line.visit_key,
        origin="dikidi",
        actor_account_id=prior.actor_account_id if prior is not None else actor_id,
        name=prior.name if prior is not None else line.name,
        category=category,
        quantity=quantity,
        gross_kopecks=price,
        source_line_id=line.id,
    )


def _manual_lines(
    base: WorkdayReportSnapshot | None,
    edit: ReportEdit,
    actor_id: UUID,
    reserved: set[UUID],
) -> dict[UUID, ReportService]:
    saved = _index(base.services, lambda item: item.occurrence_id) if base else {}
    removals = set(edit.remove_manual_occurrence_ids)
    if len(removals) != len(edit.remove_manual_occurrence_ids):
        raise _edit_error("исключаемая позиция указана несколько раз")
    if any(key not in saved or saved[key].origin != "manual" for key in removals):
        raise _edit_error("ручная позиция недоступна для удаления из новой версии")
    for key in removals:
        del saved[key]
    for key, manual in _index(
        edit.manual_services, lambda item: item.occurrence_id
    ).items():
        existing = saved.get(key)
        if (
            key in reserved
            or key in removals
            or (existing is not None and existing.origin != "manual")
        ):
            raise _edit_error("идентификатор фактической позиции уже используется")
        saved[key] = ReportService(
            **manual.model_dump(),
            origin="manual",
            actor_account_id=existing.actor_account_id
            if existing is not None
            else actor_id,
            source_line_id=None,
            matched_line_id=existing.matched_line_id if existing is not None else None,
        )
    return saved


def prepare_report_lines(
    source: ReportSourceSnapshot,
    stock: WorkdayStockSnapshot,
    base: WorkdayReportSnapshot | None,
    edit: ReportEdit,
    actor_id: UUID,
) -> ReportLines:
    observed = {
        line.id: line
        for visit in source.visits
        if visit.status not in _NOT_PERFORMED
        for line in visit.services
    }
    camouflages, sales = _stock_lines(stock, base, edit)
    reserved = set(observed) | {
        item.procedure.occurrence_id for item in camouflages.values()
    }
    confirmed = _manual_lines(base, edit, actor_id, reserved)
    excluded = set(base.excluded_source_line_ids) if base is not None else set()
    claimed = {
        item.source_line_id
        for item in camouflages.values()
        if item.source_line_id is not None
    }
    claimed.update(
        item.matched_line_id
        for item in confirmed.values()
        if item.matched_line_id is not None
    )
    matches = [
        PossibleServiceMatch(source_line_id=line.id, manual_occurrence_ids=possible)
        for line in observed.values()
        if line.id not in confirmed
        and line.id not in claimed
        and (possible := _matches(line, confirmed))
    ]
    maybe_duplicate = {match.source_line_id for match in matches}

    for line_id, decision in _index(
        edit.service_decisions, lambda item: item.line_id
    ).items():
        line = observed.get(line_id)
        if (
            line is None
            and decision.action == "exclude"
            and line_id in confirmed
            and confirmed[line_id].origin == "dikidi"
        ):
            del confirmed[line_id]
            excluded.add(line_id)
            continue
        if line is None:
            raise _edit_error("позиция DIKIDI недоступна в этой смене")
        if line_id in claimed:
            if decision.action == "exclude" and line_id in confirmed:
                del confirmed[line_id]
                continue
            raise _edit_error("позиция DIKIDI уже связана с фактической услугой")
        if decision.action == "exclude":
            confirmed.pop(line_id, None)
            excluded.add(line_id)
            continue

        excluded.discard(line_id)
        if decision.action in {"include", "confirm_distinct"}:
            possible_repeat = line_id in maybe_duplicate
            if possible_repeat and decision.action == "include":
                raise _edit_error(
                    "возможен повтор ручной услуги, подтвердите соответствие или различие"
                )
            if decision.action == "confirm_distinct" and (
                not possible_repeat or decision.reason is None
            ):
                raise _edit_error(
                    "укажите, почему это отдельная фактически оказанная услуга"
                )
            if line.fulfilled is False:
                raise _edit_error(
                    "источник явно отмечает услугу невыполненной. для исправления добавьте ручной факт"
                )
            confirmed[line_id] = _ordinary_line(
                line, actor_id, decision, confirmed.get(line_id)
            )
            continue
        if not line.reliable_slot:
            raise _edit_error("у позиции DIKIDI нет устойчивого соответствия")
        if decision.action == "match_manual":
            target = confirmed.get(decision.target_id)
            if (
                target is None
                or target.origin != "manual"
                or target.matched_line_id is not None
                or line.category == "camouflage"
            ):
                raise _edit_error("ручная позиция недоступна для сопоставления")
            confirmed[target.occurrence_id] = target.model_copy(
                update={"matched_line_id": line_id, "client_id": line.visit_key}
            )
        else:
            target = camouflages.get(decision.target_id)
            if (
                target is None
                or target.source_line_id is not None
                or line.category == "haircut"
                or (
                    line.camouflage_system is not None
                    and line.camouflage_system != target.procedure.rule.system
                )
                or (
                    line.camouflage_kind is not None
                    and line.camouflage_kind != target.procedure.rule.procedure_kind
                )
            ):
                raise _edit_error("проведённая процедура недоступна для сопоставления")
            camouflages[target.procedure.id] = target.model_copy(
                update={"source_line_id": line_id, "client_id": line.visit_key}
            )
        confirmed.pop(line_id, None)
        claimed.add(line_id)

    if set(confirmed) & claimed:
        raise _edit_error(
            "позиция уже связана с подтверждённым камуфляжем или ручной записью"
        )
    if base is None:
        for line in observed.values():
            if (
                line.default_selected
                and line.id not in excluded | claimed | maybe_duplicate
                and line.id not in confirmed
            ):
                confirmed[line.id] = _ordinary_line(line, actor_id)
    unresolved = [
        line.id
        for line in observed.values()
        if line.fulfilled is not False
        and line.id not in excluded | claimed
        and line.id not in confirmed
    ]
    return ReportLines(
        services=[confirmed[key] for key in sorted(confirmed)],
        camouflages=list(camouflages.values()),
        sales=sales,
        excluded=sorted(excluded),
        missing=sorted(unresolved),
        possible_matches=[
            match for match in matches if match.source_line_id in unresolved
        ],
    )
