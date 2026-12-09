"""Scoped, append-only facts for camouflages and their calculation rules."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from barberopt.db import Base, Timestamped
from barberopt.inventory.camouflage_procedure_schemas import (
    BASIS_POINTS,
    MAX_DIKIDI_SERVICE_ORDINAL,
    MAX_MONEY_KOPECKS,
    MAX_NORM_ML,
)
from barberopt.inventory.camouflage_stock_schemas import MAX_OPEN_PACKAGES

SYSTEM_CHECK = "system IN ('american_crew', 'kondor')"
KIND_CHECK = "procedure_kind IN ('head', 'beard')"
RULE_PARAMS_CHECK = (
    f"fixed_deduction_kopecks BETWEEN 0 AND {MAX_MONEY_KOPECKS} "
    f"AND reward_rate_bps BETWEEN 0 AND {BASIS_POINTS}"
)


class InventoryCamouflageRule(Base):
    __tablename__ = "inventory_camouflage_rules"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "published_by_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_camouflage_rule_publisher",
        ),
        CheckConstraint(SYSTEM_CHECK, name="ck_camouflage_rule_system"),
        CheckConstraint(
            "version > 0 AND (version = 1) = (published_by_account_id IS NULL)",
            name="ck_camouflage_rule_version",
        ),
        CheckConstraint(
            f"{RULE_PARAMS_CHECK} "
            f"AND head_dye_ml BETWEEN 1 AND {MAX_NORM_ML} "
            f"AND head_developer_ml BETWEEN 1 AND {MAX_NORM_ML} "
            f"AND beard_dye_ml BETWEEN 1 AND {MAX_NORM_ML} "
            f"AND beard_developer_ml BETWEEN 1 AND {MAX_NORM_ML}",
            name="ck_camouflage_rule_params",
        ),
    )

    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id"), primary_key=True
    )
    system: Mapped[str] = mapped_column(String(13), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    published_by_account_id: Mapped[UUID | None]
    head_dye_ml: Mapped[int]
    head_developer_ml: Mapped[int]
    beard_dye_ml: Mapped[int]
    beard_developer_ml: Mapped[int]
    fixed_deduction_kopecks: Mapped[int] = mapped_column(BigInteger)
    reward_rate_bps: Mapped[int]


class InventoryCamouflageServiceMap(Timestamped, Base):
    __tablename__ = "inventory_camouflage_service_maps"
    __table_args__ = (
        CheckConstraint(SYSTEM_CHECK, name="ck_camouflage_map_system"),
        CheckConstraint(KIND_CHECK, name="ck_camouflage_map_kind"),
        CheckConstraint(
            "project_id ~ '^[1-9][0-9]{0,19}$' AND "
            "external_service_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$'",
            name="ck_camouflage_map_external_keys",
        ),
    )

    connection_id: Mapped[UUID] = mapped_column(
        ForeignKey("dikidi_connections.id"), primary_key=True
    )
    project_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    external_service_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    system: Mapped[str] = mapped_column(String(13))
    procedure_kind: Mapped[str] = mapped_column(String(5))
    enabled: Mapped[bool] = mapped_column(server_default=false())
    changed_by_account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"))


class InventoryCamouflageProcedure(Base):
    __tablename__ = "inventory_camouflage_procedures"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "id", name="uq_camouflage_procedure_org_id"
        ),
        UniqueConstraint(
            "organization_id", "occurrence_id", name="uq_camouflage_occurrence"
        ),
        UniqueConstraint(
            "dikidi_source_id",
            "dikidi_visit_id",
            "dikidi_service_id",
            "dikidi_service_ordinal",
            name="uq_camouflage_dikidi_occurrence",
        ),
        ForeignKeyConstraint(
            ("organization_id", "employee_id", "branch_id"),
            (
                "employee_branches.organization_id",
                "employee_branches.employee_id",
                "employee_branches.branch_id",
            ),
            name="fk_camouflage_procedure_employee_branch",
        ),
        ForeignKeyConstraint(
            ("organization_id", "confirmed_by_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_camouflage_procedure_actor",
        ),
        ForeignKeyConstraint(
            ("organization_id", "system", "rule_version"),
            (
                "inventory_camouflage_rules.organization_id",
                "inventory_camouflage_rules.system",
                "inventory_camouflage_rules.version",
            ),
            name="fk_camouflage_procedure_rule",
        ),
        ForeignKeyConstraint(
            ("organization_id", "dye_product_id"),
            ("inventory_products.organization_id", "inventory_products.id"),
            name="fk_camouflage_procedure_dye",
        ),
        ForeignKeyConstraint(
            ("organization_id", "developer_product_id"),
            ("inventory_products.organization_id", "inventory_products.id"),
            name="fk_camouflage_procedure_developer",
        ),
        ForeignKeyConstraint(
            ("dikidi_source_id", "dikidi_visit_id"),
            ("dikidi_visits.source_id", "dikidi_visits.external_id"),
            name="fk_camouflage_procedure_dikidi_visit",
        ),
        CheckConstraint(SYSTEM_CHECK, name="ck_camouflage_procedure_system"),
        CheckConstraint(KIND_CHECK, name="ck_camouflage_procedure_kind"),
        CheckConstraint(
            "dye_product_id <> developer_product_id AND "
            f"dye_ml BETWEEN 1 AND {MAX_NORM_ML} AND "
            f"developer_ml BETWEEN 1 AND {MAX_NORM_ML}",
            name="ck_camouflage_procedure_norm",
        ),
        CheckConstraint(
            "occurred_at <= confirmed_at AND rule_effective_at <= confirmed_at "
            "AND request_digest ~ '^[a-f0-9]{64}$'",
            name="ck_camouflage_confirmation",
        ),
        CheckConstraint(
            f"{RULE_PARAMS_CHECK} AND "
            f"(service_price_kopecks IS NULL OR service_price_kopecks BETWEEN 0 AND {MAX_MONEY_KOPECKS}) "
            "AND ("
            "(reward_status = 'unknown_price' AND service_price_kopecks IS NULL AND reward_kopecks IS NULL) OR "
            "(reward_status = 'owner_decision' AND service_price_kopecks IS NOT NULL "
            "AND service_price_kopecks < fixed_deduction_kopecks AND reward_kopecks IS NULL) OR "
            "(reward_status = 'calculated' AND service_price_kopecks IS NOT NULL "
            "AND service_price_kopecks >= fixed_deduction_kopecks AND reward_kopecks IS NOT NULL "
            "AND reward_kopecks = ((service_price_kopecks - fixed_deduction_kopecks) "
            f"* reward_rate_bps + {BASIS_POINTS // 2}) / {BASIS_POINTS})"
            ")",
            name="ck_camouflage_procedure_reward",
        ),
        CheckConstraint(
            "(dikidi_connection_id IS NULL AND dikidi_project_id IS NULL "
            "AND dikidi_source_id IS NULL AND dikidi_service_id IS NULL AND dikidi_visit_id IS NULL "
            "AND dikidi_line_id IS NULL AND dikidi_service_ordinal IS NULL "
            "AND dikidi_visit_revision IS NULL) OR "
            "(dikidi_connection_id IS NOT NULL AND dikidi_project_id IS NOT NULL "
            "AND dikidi_source_id IS NOT NULL AND dikidi_service_id IS NOT NULL AND dikidi_visit_id IS NOT NULL "
            "AND dikidi_line_id IS NOT NULL AND dikidi_service_ordinal IS NOT NULL "
            f"AND dikidi_service_ordinal BETWEEN 1 AND {MAX_DIKIDI_SERVICE_ORDINAL} "
            "AND dikidi_visit_revision IS NOT NULL AND dikidi_visit_revision > 0)",
            name="ck_camouflage_procedure_dikidi_ref",
        ),
        CheckConstraint(
            f"initial_dye_packages BETWEEN 0 AND {MAX_OPEN_PACKAGES} "
            f"AND initial_developer_packages BETWEEN 0 AND {MAX_OPEN_PACKAGES}",
            name="ck_camouflage_procedure_initial_opening",
        ),
        CheckConstraint(
            "jsonb_typeof(initial_shortages) = 'array'",
            name="ck_camouflage_procedure_shortages",
        ),
        Index(
            "ix_camouflage_procedure_history",
            "organization_id",
            "branch_id",
            "occurred_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    occurrence_id: Mapped[UUID]
    branch_id: Mapped[UUID]
    employee_id: Mapped[UUID]
    confirmed_by_account_id: Mapped[UUID]
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    request_digest: Mapped[str] = mapped_column(String(64))
    system: Mapped[str] = mapped_column(String(13))
    procedure_kind: Mapped[str] = mapped_column(String(5))
    dye_product_id: Mapped[UUID]
    developer_product_id: Mapped[UUID]
    shade: Mapped[str] = mapped_column(String(160))
    rule_version: Mapped[int]
    rule_effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    dye_ml: Mapped[int]
    developer_ml: Mapped[int]
    fixed_deduction_kopecks: Mapped[int] = mapped_column(BigInteger)
    reward_rate_bps: Mapped[int]
    service_price_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    reward_status: Mapped[str] = mapped_column(String(14))
    reward_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    initial_dye_packages: Mapped[int]
    initial_developer_packages: Mapped[int]
    initial_shortages: Mapped[list[dict]] = mapped_column(JSONB)
    dikidi_connection_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("dikidi_connections.id")
    )
    dikidi_project_id: Mapped[str | None] = mapped_column(String(20))
    dikidi_source_id: Mapped[UUID | None]
    dikidi_visit_id: Mapped[str | None] = mapped_column(String(160))
    dikidi_service_id: Mapped[str | None] = mapped_column(String(64))
    dikidi_line_id: Mapped[UUID | None]
    dikidi_service_ordinal: Mapped[int | None]
    dikidi_visit_revision: Mapped[int | None]


class InventoryCamouflagePosting(Base):
    __tablename__ = "inventory_camouflage_postings"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "procedure_id"),
            (
                "inventory_camouflage_procedures.organization_id",
                "inventory_camouflage_procedures.id",
            ),
            name="fk_camouflage_posting_procedure",
        ),
        ForeignKeyConstraint(
            ("organization_id", "operation_id"),
            ("inventory_operations.organization_id", "inventory_operations.id"),
            name="fk_camouflage_posting_operation",
        ),
        ForeignKeyConstraint(
            ("organization_id", "actor_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_camouflage_posting_actor",
        ),
        UniqueConstraint(
            "organization_id", "operation_id", name="uq_camouflage_posting_operation"
        ),
        CheckConstraint(
            "reason IS NULL OR nullif(btrim(reason), '') IS NOT NULL",
            name="ck_camouflage_posting_reason",
        ),
    )

    organization_id: Mapped[UUID] = mapped_column(primary_key=True)
    procedure_id: Mapped[UUID] = mapped_column(primary_key=True)
    operation_id: Mapped[UUID]
    actor_account_id: Mapped[UUID]
    posted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    reason: Mapped[str | None] = mapped_column(String(500))
