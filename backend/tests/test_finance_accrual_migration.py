"""Upgrade populated SHIFTS-01 data without creating historical liabilities."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime
from threading import Barrier
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from conftest import ALEMBIC_INI
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_finance_accrual import (
    BACKFILL,
    entries,
    full_shift_before_report,
    manual_edit,
    workday_report,
)
from test_workday_inventory import app as app  # noqa: PLC0414 (pytest fixture)
from test_workday_inventory import day_start, login, report_payload, send
from test_workday_inventory import retail as retail  # noqa: PLC0414 (pytest fixture)
from test_workday_inventory import scenario as scenario  # noqa: PLC0414 (pytest fixture)

from barberopt.auth.models import Account, Role
from barberopt.inventory.camouflage_procedure_models import InventoryCamouflageProcedure
from barberopt.inventory.camouflage_stock_models import CamouflageVolumeEvent
from barberopt.inventory.models import InventoryMovement, InventoryOperation
from barberopt.scheduling.report_models import WorkdayReportRule, WorkdayReportVersion


@pytest.fixture
def postgres_url(bare_postgres_url, monkeypatch):
    monkeypatch.setenv("BARBEROPT_DATABASE_URL", bare_postgres_url)
    command.upgrade(Config(ALEMBIC_INI), "0012_workday_reports_inventory")
    return bare_postgres_url


def store_legacy_report(master, day, edit, session_factory):
    prepared = send(master, day + "/report/preview", edit)
    snapshot = deepcopy(prepared["snapshot"])
    del snapshot["finance_enrolled"]
    with session_factory.begin() as session:
        master_account = session.scalar(
            select(Account).where(
                Account.employee_id == UUID(snapshot["window"]["employee_id"])
            )
        )
        rule = session.get(WorkdayReportRule, (master_account.organization_id, 1))
        if rule is None:
            rule = WorkdayReportRule(
                organization_id=master_account.organization_id,
                version=1,
                effective_at=datetime.fromisoformat(snapshot["rule"]["effective_at"]),
                haircut_rate_bps=snapshot["rule"]["haircut_rate_bps"],
                sale_rate_bps=snapshot["rule"]["sale_rate_bps"],
            )
            session.add(rule)
            session.flush()
        historic = WorkdayReportVersion(
            organization_id=master_account.organization_id,
            workday_id=UUID(day.rsplit("/", 1)[-1]),
            version=1,
            actor_account_id=master_account.id,
            created_at=datetime.now(UTC),
            rule_version=1,
            state=prepared["state"],
            submission_key="legacy-shifts-report",
            request_digest="0" * 64,
            source_snapshot=prepared["source"],
            confirmation=edit,
            snapshot=snapshot,
        )
        session.add(historic)
        session.flush()
        return historic.id, snapshot


def immutable_work_history(session_factory):
    with session_factory() as session:
        return (
            {
                row.id: (row.kind, row.occurred_at)
                for row in session.scalars(select(InventoryOperation))
            },
            {
                (row.operation_id, row.position): (
                    row.quantity_before,
                    row.quantity_after,
                )
                for row in session.scalars(select(InventoryMovement))
            },
            {
                row.id: (row.dye_ml, row.developer_ml, row.reward_kopecks)
                for row in session.scalars(select(InventoryCamouflageProcedure))
            },
            {
                (row.operation_id, row.position): (row.delta_ml, row.remaining_after_ml)
                for row in session.scalars(select(CamouflageVolumeEvent))
            },
        )


def test_upgrade_preserves_reports_stock_and_requires_explicit_historical_enrollment(
    app, scenario, retail, session_factory
):
    with TestClient(app) as master, TestClient(app) as owner:
        login(master, scenario)
        login(owner, scenario, Role.OWNER)
        day, edit = full_shift_before_report(master, scenario, retail)
        report_id, old_snapshot = store_legacy_report(
            master, day, edit, session_factory
        )
        old_stock = immutable_work_history(session_factory)
        assert any(row[0] == "sale" for row in old_stock[0].values())
        assert list(old_stock[2].values()) == [(15, 15, 31_500)]
        assert old_snapshot["totals"]["earnings_kopecks"] == 188_000

        partial_day = day_start(master, scenario)
        send(master, partial_day + "/finish")
        partial_id, _ = store_legacy_report(
            master, partial_day, manual_edit(None), session_factory
        )
        command.upgrade(Config(ALEMBIC_INI), "head")
        assert immutable_work_history(session_factory) == old_stock
        assert entries(session_factory, scenario) == []
        old = master.get(day + "/report").json()["latest"]
        assert old["id"] == str(report_id) and old["snapshot"] == {
            **old_snapshot,
            "finance_enrolled": False,
        }

        partial = send(
            owner,
            BACKFILL,
            {
                "report_version_id": str(partial_id),
                "reason": "проверка неполного отчёта",
            },
            status=409,
        )
        assert partial["error"]["code"] == "finance_report_amount_incomplete"
        revised, _ = workday_report(
            owner,
            day,
            {"base_version": 1},
            "historical-not-enrolled",
            reason="ранее не включался в расчёты",
        )
        assert revised["version"] == 2 and not revised["snapshot"]["finance_enrolled"]
        assert entries(session_factory, scenario) == []
        request = {
            "report_version_id": revised["id"],
            "reason": "проверен стартовый период",
        }
        send(master, BACKFILL, request, status=403)
        stale = send(
            owner,
            BACKFILL,
            {**request, "report_version_id": str(report_id)},
            status=409,
        )
        assert stale["error"]["code"] == "finance_report_version_changed"
        booked = send(owner, BACKFILL, request)
        repeated = send(owner, BACKFILL, request)
        assert booked["state"] == "posted" and repeated["state"] == "already_posted"
        assert booked["operation_id"] == repeated["operation_id"]
        (initial,) = entries(session_factory, scenario)
        assert (
            initial.kind == "accrual"
            and initial.report_version == 2
            and initial.amount_kopecks == 188_000
        )
        assert initial.reason == request["reason"]

        corrected, _ = workday_report(
            owner,
            day,
            {"base_version": 2, "tips_kopecks": 30_000},
            "historical-enrolled-v3",
            reason="подтверждены дополнительные чаевые",
        )
        assert corrected["snapshot"]["finance_enrolled"]
        assert [row.amount_kopecks for row in entries(session_factory, scenario)] == [
            188_000,
            5_000,
        ]
        assert immutable_work_history(session_factory) == old_stock
        versions = owner.get(day + "/report/versions").json()
        assert (
            versions[-1]["snapshot"] == old["snapshot"]
            and versions[-1]["id"] == old["id"]
        )


def test_backfill_and_new_report_version_serialize_on_one_organization(
    app, scenario, session_factory
):
    with (
        TestClient(app) as master,
        TestClient(app) as owner,
        TestClient(app) as other_owner,
    ):
        login(master, scenario)
        login(owner, scenario, Role.OWNER)
        login(other_owner, scenario, Role.OWNER)
        day = day_start(master, scenario)
        send(master, day + "/finish")
        edit = manual_edit()
        report_id, _ = store_legacy_report(master, day, edit, session_factory)
        command.upgrade(Config(ALEMBIC_INI), "head")
        revision = {
            "base_version": 1,
            "manual_services": [
                {**edit["manual_services"][0], "gross_kopecks": 100_000}
            ],
        }
        prepared = send(owner, day + "/report/preview", revision)
        backfill_body = {
            "report_version_id": str(report_id),
            "reason": "подтверждена дата учёта",
        }
        revision_body = report_payload(
            revision, prepared, "racing-historic-revision", reason="уточнена сумма"
        )
        gate = Barrier(2)

        def post(client, route, payload):
            gate.wait(timeout=10)
            return client.post(route, json=payload)

        with ThreadPoolExecutor(max_workers=2) as pool:
            inclusion = pool.submit(post, owner, BACKFILL, backfill_body)
            confirmation = pool.submit(
                post, other_owner, day + "/report/confirm", revision_body
            )
            backfilled, confirmed = (
                inclusion.result(timeout=30),
                confirmation.result(timeout=30),
            )
        assert sorted((backfilled.status_code, confirmed.status_code)) == [200, 409]
        if backfilled.status_code == 200:
            assert confirmed.json()["error"]["code"] == "workday_report_stale_preview"
            assert [
                row.amount_kopecks for row in entries(session_factory, scenario)
            ] == [100_000]
            fresh = send(owner, day + "/report/preview", revision)
            send(
                owner,
                day + "/report/confirm",
                {**revision_body, "preview_token": fresh["preview_token"]},
            )
            assert [
                row.amount_kopecks for row in entries(session_factory, scenario)
            ] == [100_000, -45_000]
        else:
            assert (
                backfilled.json()["error"]["code"] == "finance_report_version_changed"
            )
            assert entries(session_factory, scenario) == []
            send(
                owner,
                BACKFILL,
                {**backfill_body, "report_version_id": confirmed.json()["id"]},
            )
            assert [
                row.amount_kopecks for row in entries(session_factory, scenario)
            ] == [55_000]
