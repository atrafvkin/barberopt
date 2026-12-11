"""Prepare and append a confirmed report within the existing workday boundary."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from barberopt.auth.models import Account, Role
from barberopt.errors import APIError
from barberopt.finance.accrual import accrue_confirmed_report, is_enrolled
from barberopt.inventory.access import lock_inventory
from barberopt.scheduling.report_dikidi import observed_report_source
from barberopt.scheduling.report_earnings import calculate_earnings
from barberopt.scheduling.report_editing import prepare_report_lines
from barberopt.scheduling.report_models import WorkdayReportRule, WorkdayReportVersion
from barberopt.scheduling.report_rules import read_rule, rule_view, store_rule
from barberopt.scheduling.report_schemas import (
    ReportConfirmation,
    ReportCorrection,
    ReportEdit,
    ReportPreview,
    ReportSourceSnapshot,
    ReportVersionView,
    ReportView,
    ReportWindow,
    WorkdayReportSnapshot,
)
from barberopt.scheduling.workday_access import get_workday, workday_corrections
from barberopt.scheduling.workday_inventory import workday_stock_snapshot
from barberopt.scheduling.workday_models import Workday


def _digest(*values: object) -> str:
    return sha256(
        json.dumps(
            values, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


def latest_report(session: Session, day: Workday) -> WorkdayReportVersion | None:
    table = WorkdayReportVersion
    return session.scalar(
        select(table)
        .where(table.organization_id == day.organization_id, table.workday_id == day.id)
        .order_by(table.version.desc())
        .limit(1)
    )


def version_view(row: WorkdayReportVersion) -> ReportVersionView:
    return ReportVersionView(
        id=row.id,
        version=row.version,
        actor_account_id=row.actor_account_id,
        created_at=row.created_at,
        state=row.state,
        revision_reason=row.revision_reason,
        confirmation=ReportEdit.model_validate(row.confirmation),
        source=ReportSourceSnapshot.model_validate(row.source_snapshot),
        snapshot=WorkdayReportSnapshot.model_validate(row.snapshot),
    )


def report_history(
    session: Session, account: Account, workday_id: UUID, *, offset: int, limit: int
) -> list[ReportVersionView]:
    day = get_workday(session, account, workday_id)
    table = WorkdayReportVersion
    rows = session.scalars(
        select(table)
        .where(table.organization_id == day.organization_id, table.workday_id == day.id)
        .order_by(table.version.desc())
        .offset(offset)
        .limit(limit)
    )
    return [version_view(row) for row in rows]


def _require_editor(account: Account, stored: WorkdayReportVersion | None) -> None:
    allowed = (
        account.role == Role.MASTER
        if stored is None
        else account.role == Role.OWNER
        or (account.role == Role.MASTER and stored.state == "review_required")
    )
    if not allowed:
        raise APIError(
            403,
            "workday_report_forbidden",
            "недостаточно полномочий для подтверждения этой версии",
        )


def correction_views(session: Session, day: Workday) -> list[ReportCorrection]:
    return [
        ReportCorrection(
            id=row.id,
            amount_kopecks=row.amount_kopecks,
            state=row.status,
            proposed_at=row.proposed_at,
            cancelled_at=row.cancelled_at,
        )
        for row in workday_corrections(session, day)
    ]


def _workday_window(day: Workday) -> ReportWindow:
    if day.ended_at is None:
        raise APIError(409, "workday_still_active", "сначала завершите рабочую смену")
    tz = ZoneInfo(day.timezone)
    last = max(day.checked_in_at, day.ended_at - timedelta(microseconds=1))
    return ReportWindow(
        workday_id=day.id,
        branch_id=day.branch_id,
        employee_id=day.employee_id,
        timezone=day.timezone,
        begins_at=day.checked_in_at,
        ends_at=day.ended_at,
        local_start_date=day.checked_in_at.astimezone(tz).date(),
        local_end_date=last.astimezone(tz).date(),
    )


def _prepare(
    session: Session,
    account: Account,
    day: Workday,
    stored: WorkdayReportVersion | None,
    edit: ReportEdit,
    *,
    lock_source: bool = False,
) -> tuple[ReportPreview, WorkdayReportRule]:
    base_version = stored.version if stored is not None else None
    if edit.base_version != base_version:
        raise APIError(
            409, "workday_report_version_changed", "загрузите последнюю версию отчёта"
        )
    window = _workday_window(day)
    at = datetime.now(UTC)
    source = observed_report_source(session, day, at, lock=lock_source)
    stock = workday_stock_snapshot(session, day)
    base = (
        WorkdayReportSnapshot.model_validate(stored.snapshot)
        if stored is not None
        else None
    )
    version = (
        session.get(WorkdayReportRule, (day.organization_id, stored.rule_version))
        if stored is not None
        else read_rule(session, account, at)
    )
    rule = base.rule if base is not None else rule_view(version)
    lines = prepare_report_lines(source, stock, base, edit, account.id)
    tips = (
        edit.tips_kopecks
        if "tips_kopecks" in edit.model_fields_set
        else base.totals.tips_kopecks
        if base is not None
        else None
    )

    complete = edit.services_complete
    if complete is None:
        complete = (base is not None and base.services_complete) or (
            source.coverage == "fresh"
            and all(
                visit.complete_composition
                or visit.status in {"cancelled", "no_show", "removed"}
                for visit in source.visits
            )
        )
    service_complete = (
        complete and not lines.missing and not stock.camouflage_candidates
    )
    sales_complete = not stock.sale_candidates
    totals = calculate_earnings(
        lines.services,
        lines.camouflages,
        lines.sales,
        rule=rule,
        tips=tips,
        services_complete=service_complete,
        sales_complete=sales_complete,
    )

    reasons = []
    if not service_complete:
        reasons.append("services_not_confirmed_complete")
    if stock.sale_candidates:
        reasons.append("unlinked_sales")
    if stock.camouflage_candidates:
        reasons.append("unlinked_camouflage")
    if totals.clients is None:
        reasons.append("clients_unknown")
    if totals.services_kopecks is None:
        reasons.append("service_amount_unconfirmed")
    if totals.sales_kopecks is None:
        reasons.append("sale_amount_unconfirmed")
    if tips is None:
        reasons.append("tips_unconfirmed")
    if totals.earnings_kopecks is None:
        reasons.append("earnings_incomplete")

    snapshot = WorkdayReportSnapshot(
        window=window,
        finance_enrolled=is_enrolled(session, day, stored),
        rule=rule,
        services=lines.services,
        camouflages=lines.camouflages,
        sales=lines.sales,
        corrections=correction_views(session, day),
        excluded_source_line_ids=lines.excluded,
        services_complete=service_complete,
        sales_complete=sales_complete,
        totals=totals,
        review_reasons=reasons,
        stock_reconciliation_required=(
            any(item.fact.status == "reconciliation_required" for item in lines.sales)
            or any(
                item.procedure.status == "reconciliation_required"
                for item in lines.camouflages
            )
        ),
    )
    token = _digest(
        "workday-report-preview-v1",
        str(account.id),
        str(day.organization_id),
        base_version,
        edit.model_dump(mode="json", exclude_unset=True),
        source.model_dump(mode="json"),
        snapshot.model_dump(mode="json"),
        [sale.model_dump(mode="json") for sale in stock.sale_candidates],
        [item.model_dump(mode="json") for item in stock.camouflage_candidates],
    )
    return ReportPreview(
        base_version=base_version,
        state="review_required" if reasons else "complete",
        preview_token=token,
        source=source,
        snapshot=snapshot,
        possible_service_matches=lines.possible_matches,
        unresolved_source_line_ids=lines.missing,
        sale_candidates=stock.sale_candidates,
        camouflage_candidates=stock.camouflage_candidates,
    ), version


def get_report(session: Session, account: Account, day_id: UUID) -> ReportView:
    day = get_workday(session, account, day_id)
    stored = latest_report(session, day)
    if stored is not None:
        return ReportView(latest=version_view(stored), draft=None)
    if day.ended_at is None:
        return ReportView(latest=None, draft=None)
    lock_inventory(session, account.organization_id)
    day = get_workday(session, account, day_id)
    stored = latest_report(session, day)
    if stored is not None:
        return ReportView(latest=version_view(stored), draft=None)
    draft, _ = _prepare(session, account, day, None, ReportEdit(), lock_source=True)
    return ReportView(latest=None, draft=draft)


def preview_report(
    session: Session, account: Account, day_id: UUID, edit: ReportEdit
) -> ReportPreview:
    lock_inventory(session, account.organization_id)
    day = get_workday(session, account, day_id)
    stored = latest_report(session, day)
    _require_editor(account, stored)
    return _prepare(session, account, day, stored, edit, lock_source=True)[0]


def confirm_report(
    session: Session, account: Account, day_id: UUID, command: ReportConfirmation
) -> ReportVersionView:
    if not command.actually_confirmed:
        raise APIError(
            422,
            "workday_report_confirmation_required",
            "подтвердите фактические сведения отчёта",
        )
    lock_inventory(session, account.organization_id)
    day = get_workday(session, account, day_id)
    table = WorkdayReportVersion
    edit_json = command.edit.model_dump(mode="json", exclude_unset=True)
    digest = _digest("workday-report-submission-v1", command.reason, edit_json)
    replay = session.scalar(
        select(table).where(
            table.organization_id == account.organization_id,
            table.workday_id == day.id,
            table.submission_key == command.key,
        )
    )
    if replay is not None:
        if replay.actor_account_id != account.id or not compare_digest(
            replay.request_digest, digest
        ):
            raise APIError(
                409,
                "workday_report_key_conflict",
                "ключ подтверждения уже используется",
            )
        return version_view(replay)

    stored = latest_report(session, day)
    _require_editor(account, stored)
    if stored is not None and command.reason is None:
        raise APIError(
            422, "workday_report_revision_reason", "укажите причину новой версии"
        )
    if stored is None and command.reason is not None:
        raise APIError(
            422,
            "workday_report_revision_reason",
            "для первой версии причина корректировки не нужна",
        )
    preview, rule = _prepare(
        session, account, day, stored, command.edit, lock_source=True
    )
    if not compare_digest(command.preview_token, preview.preview_token):
        raise APIError(
            409,
            "workday_report_stale_preview",
            "данные изменились, обновите предпросмотр",
        )
    store_rule(session, rule)
    row = WorkdayReportVersion(
        organization_id=day.organization_id,
        workday_id=day.id,
        version=1 if stored is None else stored.version + 1,
        actor_account_id=account.id,
        created_at=datetime.now(UTC),
        rule_version=rule.version,
        state=preview.state,
        submission_key=command.key,
        request_digest=digest,
        revision_reason=command.reason,
        confirmation=edit_json,
        source_snapshot=preview.source.model_dump(mode="json"),
        snapshot=preview.snapshot.model_dump(mode="json"),
    )
    session.add(row)
    session.flush()
    accrue_confirmed_report(session, account, day, row)
    return version_view(row)
