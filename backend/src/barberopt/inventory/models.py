import unicodedata
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from barberopt.db import Base, Timestamped

MAX_QUANTITY = 1_000_000_000
MAX_PURCHASE_FACTOR = 1_000_000
MAX_RECENT_MINUTES = 1_440
MAX_RETAIL_PRICE_KOPECKS = 9_007_199_254_740_991
MAX_CONTAINER_CAPACITY_ML = 1_000_000

ADMIN_CAPABILITIES = ("receipt", "move", "transfer", "count")
OPERATION_KINDS = (
    "receipt",
    "issue",
    "replace",
    "finish",
    "move",
    "transfer",
    "sale",
    "count",
    "opening",
    "camouflage_open",
    "camouflage_consume",
    "camouflage_correct",
    "camouflage_report",
    "camouflage_reconcile",
)


def normalize_label(label: str) -> str:
    value = unicodedata.normalize("NFKC", label).casefold()
    value = value.translate(str.maketrans({"’": "'", "‘": "'", "‑": "-", "‐": "-"}))
    return " ".join(value.split())


def _named_value(context: Any) -> str:
    return normalize_label(context.get_current_parameters()["name"])


class InventoryCategory(Timestamped, Base):
    __tablename__ = "inventory_categories"
    __table_args__ = (
        UniqueConstraint("organization_id", "id", name="uq_inventory_category_org_id"),
        UniqueConstraint(
            "organization_id", "normalized_name", name="uq_inventory_category_org_name"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id"))
    name: Mapped[str] = mapped_column(String(160))
    normalized_name: Mapped[str] = mapped_column(Text, default=_named_value)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InventoryProduct(Timestamped, Base):
    __tablename__ = "inventory_products"
    __table_args__ = (
        UniqueConstraint("organization_id", "id", name="uq_inventory_product_org_id"),
        ForeignKeyConstraint(
            ("organization_id", "category_id"),
            ("inventory_categories.organization_id", "inventory_categories.id"),
            name="fk_inventory_product_category",
        ),
        CheckConstraint(
            "purpose IN ('sale', 'work', 'both')", name="ck_inventory_product_purpose"
        ),
        CheckConstraint(
            f"purchase_factor BETWEEN 1 AND {MAX_PURCHASE_FACTOR} "
            "AND (purchase_factor = 1 OR "
            "(purchase_unit IS NOT NULL AND purchase_unit <> stock_unit))",
            name="ck_inventory_product_purchase_factor",
        ),
        CheckConstraint(
            "retail_price_kopecks IS NULL OR "
            f"(retail_price_kopecks BETWEEN 0 AND {MAX_RETAIL_PRICE_KOPECKS} "
            "AND retail_price_updated_at IS NOT NULL)",
            name="ck_inventory_product_retail_price",
        ),
        CheckConstraint(
            "(camouflage_system IS NULL AND camouflage_component IS NULL "
            "AND container_capacity_ml IS NULL) OR "
            "(camouflage_system IS NOT NULL AND camouflage_component IS NOT NULL "
            "AND container_capacity_ml IS NOT NULL "
            "AND camouflage_system IN ('american_crew', 'kondor') "
            "AND camouflage_component IN ('dye', 'developer') "
            f"AND container_capacity_ml BETWEEN 1 AND {MAX_CONTAINER_CAPACITY_ML})",
            name="ck_inventory_product_camouflage",
        ),
        Index("ix_inventory_product_category", "organization_id", "category_id"),
        Index("ix_inventory_product_name", "organization_id", "normalized_name"),
        Index("ix_inventory_product_sku", "organization_id", "normalized_sku"),
        Index("ix_inventory_product_barcode", "organization_id", "normalized_barcode"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    category_id: Mapped[UUID]
    name: Mapped[str] = mapped_column(String(160))
    normalized_name: Mapped[str] = mapped_column(Text, default=_named_value)
    original_name: Mapped[str | None] = mapped_column(String(250))
    brand: Mapped[str | None] = mapped_column(String(160))
    normalized_brand: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(String(1000))
    attributes: Mapped[dict[str, str | list[str]]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    packaging: Mapped[str | None] = mapped_column(String(120))
    normalized_packaging: Mapped[str | None] = mapped_column(Text)
    variant: Mapped[str | None] = mapped_column(String(160))
    normalized_variant: Mapped[str | None] = mapped_column(Text)
    stock_unit: Mapped[str] = mapped_column(String(40))
    purpose: Mapped[str] = mapped_column(String(8))
    purchase_unit: Mapped[str | None] = mapped_column(String(40))
    purchase_factor: Mapped[int] = mapped_column(default=1, server_default="1")
    manufacturer_sku: Mapped[str | None] = mapped_column(String(120))
    normalized_sku: Mapped[str | None] = mapped_column(Text)
    barcode: Mapped[str | None] = mapped_column(String(80))
    normalized_barcode: Mapped[str | None] = mapped_column(Text)
    manufacturer_url: Mapped[str | None] = mapped_column(String(2048))
    retail_price_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    retail_price_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    retail_price_import_source: Mapped[str | None] = mapped_column(String(160))
    camouflage_system: Mapped[str | None] = mapped_column(String(24))
    camouflage_component: Mapped[str | None] = mapped_column(String(16))
    container_capacity_ml: Mapped[int | None]
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InventoryLocation(Timestamped, Base):
    __tablename__ = "inventory_locations"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "branch_id", "id", name="uq_inventory_location_scope_id"
        ),
        ForeignKeyConstraint(
            ("organization_id", "branch_id"),
            ("branches.organization_id", "branches.id"),
            name="fk_inventory_location_branch",
        ),
        CheckConstraint(
            "kind IN ('closed', 'common', 'chair')", name="ck_inventory_location_kind"
        ),
        Index(
            "uq_inventory_location_active_name",
            "organization_id",
            "branch_id",
            "normalized_name",
            unique=True,
            postgresql_where=text("archived_at IS NULL"),
        ),
        Index(
            "uq_inventory_location_active_default",
            "organization_id",
            "branch_id",
            "kind",
            unique=True,
            postgresql_where=text(
                "archived_at IS NULL AND kind IN ('closed', 'common')"
            ),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    branch_id: Mapped[UUID]
    kind: Mapped[str] = mapped_column(String(8))
    name: Mapped[str] = mapped_column(String(160))
    normalized_name: Mapped[str] = mapped_column(Text, default=_named_value)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InventoryBalance(Base):
    __tablename__ = "inventory_balances"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "branch_id", "location_id"),
            (
                "inventory_locations.organization_id",
                "inventory_locations.branch_id",
                "inventory_locations.id",
            ),
            name="fk_inventory_balance_location",
        ),
        ForeignKeyConstraint(
            ("organization_id", "product_id"),
            ("inventory_products.organization_id", "inventory_products.id"),
            name="fk_inventory_balance_product",
        ),
        CheckConstraint(
            f"quantity BETWEEN 0 AND {MAX_QUANTITY}",
            name="ck_inventory_balance_quantity",
        ),
        CheckConstraint("version > 0", name="ck_inventory_balance_version"),
        Index("ix_inventory_balance_product", "organization_id", "product_id"),
    )

    organization_id: Mapped[UUID] = mapped_column(primary_key=True)
    branch_id: Mapped[UUID] = mapped_column(primary_key=True)
    location_id: Mapped[UUID] = mapped_column(primary_key=True)
    product_id: Mapped[UUID] = mapped_column(primary_key=True)
    quantity: Mapped[int]
    version: Mapped[int] = mapped_column(BigInteger, default=1, server_default="1")


class InventoryOperation(Base):
    __tablename__ = "inventory_operations"
    __table_args__ = (
        UniqueConstraint("organization_id", "id", name="uq_inventory_operation_org_id"),
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_inventory_operation_idempotency",
        ),
        ForeignKeyConstraint(
            ("organization_id", "actor_account_id"),
            ("accounts.organization_id", "accounts.id"),
            name="fk_inventory_operation_account",
        ),
        ForeignKeyConstraint(
            ("organization_id", "actor_employee_id"),
            ("employees.organization_id", "employees.id"),
            name="fk_inventory_operation_employee",
        ),
        ForeignKeyConstraint(
            ("organization_id", "seller_employee_id", "seller_branch_id"),
            (
                "employee_branches.organization_id",
                "employee_branches.employee_id",
                "employee_branches.branch_id",
            ),
            name="fk_inventory_operation_seller",
        ),
        CheckConstraint(
            "kind IN (" + ", ".join(f"'{kind}'" for kind in OPERATION_KINDS) + ")",
            name="ck_inventory_operation_kind",
        ),
        CheckConstraint(
            "(seller_employee_id IS NULL) = (seller_branch_id IS NULL) "
            "AND (kind = 'sale') = (seller_employee_id IS NOT NULL)",
            name="ck_inventory_operation_seller",
        ),
        CheckConstraint(
            "kind = 'sale' OR (suggested_unit_price_kopecks IS NULL "
            "AND actual_sale_total_kopecks IS NULL)",
            name="ck_inventory_operation_sale_price_kind",
        ),
        CheckConstraint(
            f"(suggested_unit_price_kopecks IS NULL OR suggested_unit_price_kopecks BETWEEN 0 AND {MAX_RETAIL_PRICE_KOPECKS}) "
            f"AND (actual_sale_total_kopecks IS NULL OR actual_sale_total_kopecks BETWEEN 0 AND {MAX_RETAIL_PRICE_KOPECKS})",
            name="ck_inventory_operation_sale_price_bounds",
        ),
        CheckConstraint(
            "length(idempotency_key) > 0 AND length(request_digest) = 64",
            name="ck_inventory_operation_request",
        ),
        CheckConstraint(
            "kind <> 'count' OR nullif(btrim(reason), '') IS NOT NULL",
            name="ck_inventory_operation_count_reason",
        ),
        CheckConstraint(
            "kind NOT IN ('camouflage_correct', 'camouflage_report', 'camouflage_reconcile') "
            "OR nullif(btrim(reason), '') IS NOT NULL",
            name="ck_inventory_operation_camouflage_reason",
        ),
        Index("ix_inventory_operation_period", "organization_id", "occurred_at"),
        Index(
            "ix_inventory_operation_seller",
            "organization_id",
            "seller_employee_id",
            "occurred_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    kind: Mapped[str] = mapped_column(String(24))
    actor_account_id: Mapped[UUID]
    actor_employee_id: Mapped[UUID | None]
    seller_employee_id: Mapped[UUID | None]
    seller_branch_id: Mapped[UUID | None]
    suggested_unit_price_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    actual_sale_total_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_digest: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(String(500))
    comment: Mapped[str | None] = mapped_column(String(500))
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class InventoryMovement(Base):
    __tablename__ = "inventory_movements"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "operation_id"),
            ("inventory_operations.organization_id", "inventory_operations.id"),
            name="fk_inventory_movement_operation",
        ),
        ForeignKeyConstraint(
            ("organization_id", "branch_id", "location_id"),
            (
                "inventory_locations.organization_id",
                "inventory_locations.branch_id",
                "inventory_locations.id",
            ),
            name="fk_inventory_movement_location",
        ),
        ForeignKeyConstraint(
            ("organization_id", "product_id"),
            ("inventory_products.organization_id", "inventory_products.id"),
            name="fk_inventory_movement_product",
        ),
        CheckConstraint(
            f"quantity_before BETWEEN 0 AND {MAX_QUANTITY} OR quantity_before IS NULL",
            name="ck_inventory_movement_before",
        ),
        CheckConstraint(
            f"quantity_after BETWEEN 0 AND {MAX_QUANTITY} AND "
            "quantity_after = CAST(coalesce(quantity_before, 0) AS BIGINT) + quantity_delta",
            name="ck_inventory_movement_after",
        ),
        CheckConstraint("position >= 0", name="ck_inventory_movement_position"),
        CheckConstraint(
            "(part IN ('receipt', 'issue_in', 'move_in', 'transfer_in') AND quantity_delta > 0) OR "
            "(part IN ('issue_out', 'consume', 'move_out', 'transfer_out', 'sale') AND quantity_delta < 0) OR "
            "part IN ('count', 'opening')",
            name="ck_inventory_movement_part",
        ),
        CheckConstraint(
            "(receipt_input_quantity IS NULL AND receipt_input_unit IS NULL "
            "AND receipt_factor IS NULL) OR "
            f"(receipt_input_quantity BETWEEN 1 AND {MAX_QUANTITY} "
            "AND receipt_input_quantity IS NOT NULL AND receipt_input_unit IS NOT NULL "
            f"AND receipt_factor BETWEEN 1 AND {MAX_PURCHASE_FACTOR} "
            "AND receipt_factor IS NOT NULL "
            "AND quantity_delta = CAST(receipt_input_quantity AS BIGINT) * receipt_factor)",
            name="ck_inventory_movement_receipt",
        ),
        Index(
            "ix_inventory_movement_location",
            "organization_id",
            "branch_id",
            "location_id",
            "product_id",
        ),
        Index("ix_inventory_movement_product", "organization_id", "product_id"),
    )

    operation_id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[UUID]
    branch_id: Mapped[UUID]
    location_id: Mapped[UUID]
    product_id: Mapped[UUID]
    quantity_delta: Mapped[int]
    part: Mapped[str] = mapped_column(String(24))
    quantity_before: Mapped[int | None]
    quantity_after: Mapped[int]
    receipt_input_quantity: Mapped[int | None]
    receipt_input_unit: Mapped[str | None] = mapped_column(String(40))
    receipt_factor: Mapped[int | None]
    comment: Mapped[str | None] = mapped_column(String(500))


class InventoryBranchSettings(Base):
    __tablename__ = "inventory_branch_settings"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "branch_id"),
            ("branches.organization_id", "branches.id"),
            name="fk_inventory_settings_branch",
        ),
        CheckConstraint(
            f"recent_restock_minutes BETWEEN 1 AND {MAX_RECENT_MINUTES}",
            name="ck_inventory_settings_recent_minutes",
        ),
    )

    organization_id: Mapped[UUID] = mapped_column(primary_key=True)
    branch_id: Mapped[UUID] = mapped_column(primary_key=True)
    recent_restock_minutes: Mapped[int | None]


class InventoryStockPolicy(Base):
    __tablename__ = "inventory_stock_policies"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "branch_id"),
            ("branches.organization_id", "branches.id"),
            name="fk_inventory_policy_branch",
        ),
        ForeignKeyConstraint(
            ("organization_id", "product_id"),
            ("inventory_products.organization_id", "inventory_products.id"),
            name="fk_inventory_policy_product",
        ),
        CheckConstraint(
            f"minimum_quantity BETWEEN 0 AND {MAX_QUANTITY}",
            name="ck_inventory_policy_minimum",
        ),
        CheckConstraint(
            f"target_quantity BETWEEN 0 AND {MAX_QUANTITY}",
            name="ck_inventory_policy_target",
        ),
    )

    organization_id: Mapped[UUID] = mapped_column(primary_key=True)
    branch_id: Mapped[UUID] = mapped_column(primary_key=True)
    product_id: Mapped[UUID] = mapped_column(primary_key=True)
    minimum_quantity: Mapped[int | None]
    target_quantity: Mapped[int | None]


class InventoryChairPreference(Timestamped, Base):
    __tablename__ = "inventory_chair_preferences"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "employee_id", "branch_id"),
            (
                "employee_branches.organization_id",
                "employee_branches.employee_id",
                "employee_branches.branch_id",
            ),
            name="fk_inventory_preference_employee_branch",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ("organization_id", "branch_id", "location_id"),
            (
                "inventory_locations.organization_id",
                "inventory_locations.branch_id",
                "inventory_locations.id",
            ),
            name="fk_inventory_preference_location",
        ),
    )

    organization_id: Mapped[UUID] = mapped_column(primary_key=True)
    branch_id: Mapped[UUID] = mapped_column(primary_key=True)
    employee_id: Mapped[UUID] = mapped_column(primary_key=True)
    location_id: Mapped[UUID]


class InventoryAdminGrant(Base):
    __tablename__ = "inventory_admin_grants"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "account_id", "branch_id"),
            (
                "account_branches.organization_id",
                "account_branches.account_id",
                "account_branches.branch_id",
            ),
            name="fk_inventory_grant_account_branch",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "capability IN ('receipt', 'move', 'transfer', 'count')",
            name="ck_inventory_grant_capability",
        ),
    )

    organization_id: Mapped[UUID] = mapped_column(primary_key=True)
    branch_id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID] = mapped_column(primary_key=True)
    capability: Mapped[str] = mapped_column(String(24), primary_key=True)
