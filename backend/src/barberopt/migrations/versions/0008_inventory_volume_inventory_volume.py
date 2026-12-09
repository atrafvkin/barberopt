"""Add tracked camouflage packages and sale price snapshots.

Revision ID: 0008_inventory_volume
Revises: 0007_inventory
"""

import sqlalchemy as sa
from alembic import op

revision = "0008_inventory_volume"
down_revision = "0007_inventory"
branch_labels = None
depends_on = None

old_kinds = "kind IN ('receipt', 'issue', 'replace', 'finish', 'move', 'transfer', 'sale', 'count', 'opening')"
new_kinds = old_kinds[:-1] + (
    ", 'camouflage_open', 'camouflage_consume', 'camouflage_correct', "
    "'camouflage_report', 'camouflage_reconcile')"
)


def upgrade() -> None:
    op.create_table(
        "inventory_camouflage_packages",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("branch_id", sa.Uuid(), nullable=False),
        sa.Column("location_id", sa.Uuid(), nullable=False),
        sa.Column("product_id", sa.Uuid(), nullable=False),
        sa.Column("opening_operation_id", sa.Uuid(), nullable=False),
        sa.Column("opening_position", sa.Integer(), nullable=False),
        sa.Column("capacity_ml", sa.Integer(), nullable=False),
        sa.Column("remaining_ml", sa.Integer(), nullable=False),
        sa.Column("version", sa.BigInteger(), server_default="1", nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reported_empty_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(closed_at IS NULL) = (remaining_ml > 0) AND (reported_empty_at IS NULL OR closed_at IS NULL)",
            name="ck_camouflage_package_state",
        ),
        sa.CheckConstraint(
            "capacity_ml BETWEEN 1 AND 1000000 AND remaining_ml BETWEEN 0 AND capacity_ml",
            name="ck_camouflage_package_capacity",
        ),
        sa.CheckConstraint(
            "opening_position > 0 AND version > 0", name="ck_camouflage_package_version"
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "branch_id", "location_id"],
            [
                "inventory_locations.organization_id",
                "inventory_locations.branch_id",
                "inventory_locations.id",
            ],
            name="fk_camouflage_package_location",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "opening_operation_id"],
            ["inventory_operations.organization_id", "inventory_operations.id"],
            name="fk_camouflage_package_opening",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "product_id"],
            ["inventory_products.organization_id", "inventory_products.id"],
            name="fk_camouflage_package_product",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "opening_operation_id",
            "opening_position",
            name="uq_camouflage_package_opening",
        ),
        sa.UniqueConstraint(
            "organization_id", "id", name="uq_camouflage_package_org_id"
        ),
    )
    op.create_index(
        "ix_camouflage_package_stock",
        "inventory_camouflage_packages",
        ["organization_id", "branch_id", "product_id", "opened_at"],
        unique=False,
    )
    op.create_table(
        "inventory_camouflage_volume_events",
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("package_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(length=24), nullable=False),
        sa.Column("delta_ml", sa.Integer(), nullable=False),
        sa.Column("remaining_before_ml", sa.Integer(), nullable=True),
        sa.Column("remaining_after_ml", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "(action IN ('open', 'legacy_reconcile') AND remaining_before_ml IS NULL AND delta_ml > 0) OR (action = 'procedure' AND remaining_before_ml IS NOT NULL AND delta_ml < 0) OR (action = 'correction' AND remaining_before_ml IS NOT NULL) OR (action = 'reported_empty' AND remaining_before_ml IS NOT NULL AND delta_ml = 0)",
            name="ck_camouflage_volume_action",
        ),
        sa.CheckConstraint(
            "position > 0 AND (remaining_before_ml BETWEEN 0 AND 1000000 OR remaining_before_ml IS NULL)",
            name="ck_camouflage_volume_before",
        ),
        sa.CheckConstraint(
            "remaining_after_ml BETWEEN 0 AND 1000000 AND delta_ml = remaining_after_ml - coalesce(remaining_before_ml, 0)",
            name="ck_camouflage_volume_after",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "operation_id"],
            ["inventory_operations.organization_id", "inventory_operations.id"],
            name="fk_camouflage_volume_operation",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "package_id"],
            [
                "inventory_camouflage_packages.organization_id",
                "inventory_camouflage_packages.id",
            ],
            name="fk_camouflage_volume_package",
        ),
        sa.PrimaryKeyConstraint("operation_id", "position"),
    )
    op.create_index(
        "ix_camouflage_volume_package",
        "inventory_camouflage_volume_events",
        ["organization_id", "package_id"],
        unique=False,
    )
    op.add_column(
        "inventory_operations",
        sa.Column("suggested_unit_price_kopecks", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "inventory_operations",
        sa.Column("actual_sale_total_kopecks", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "inventory_products",
        sa.Column("retail_price_kopecks", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "inventory_products",
        sa.Column("retail_price_updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "inventory_products",
        sa.Column("retail_price_import_source", sa.String(length=160), nullable=True),
    )
    op.add_column(
        "inventory_products",
        sa.Column("camouflage_system", sa.String(length=24), nullable=True),
    )
    op.add_column(
        "inventory_products",
        sa.Column("camouflage_component", sa.String(length=16), nullable=True),
    )
    op.add_column(
        "inventory_products",
        sa.Column("container_capacity_ml", sa.Integer(), nullable=True),
    )

    op.drop_constraint(
        "ck_inventory_operation_kind", "inventory_operations", type_="check"
    )
    op.create_check_constraint(
        "ck_inventory_operation_kind", "inventory_operations", new_kinds
    )
    op.create_check_constraint(
        "ck_inventory_operation_sale_price_kind",
        "inventory_operations",
        "kind = 'sale' OR (suggested_unit_price_kopecks IS NULL "
        "AND actual_sale_total_kopecks IS NULL)",
    )
    op.create_check_constraint(
        "ck_inventory_operation_sale_price_bounds",
        "inventory_operations",
        "(suggested_unit_price_kopecks IS NULL "
        "OR suggested_unit_price_kopecks BETWEEN 0 AND 9007199254740991) "
        "AND (actual_sale_total_kopecks IS NULL "
        "OR actual_sale_total_kopecks BETWEEN 0 AND 9007199254740991)",
    )
    op.create_check_constraint(
        "ck_inventory_operation_camouflage_reason",
        "inventory_operations",
        "kind NOT IN ('camouflage_correct', 'camouflage_report', 'camouflage_reconcile') "
        "OR nullif(btrim(reason), '') IS NOT NULL",
    )
    op.create_check_constraint(
        "ck_inventory_product_retail_price",
        "inventory_products",
        "retail_price_kopecks IS NULL OR "
        "(retail_price_kopecks BETWEEN 0 AND 9007199254740991 "
        "AND retail_price_updated_at IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_inventory_product_camouflage",
        "inventory_products",
        "(camouflage_system IS NULL AND camouflage_component IS NULL "
        "AND container_capacity_ml IS NULL) OR "
        "(camouflage_system IS NOT NULL AND camouflage_component IS NOT NULL "
        "AND container_capacity_ml IS NOT NULL "
        "AND camouflage_system IN ('american_crew', 'kondor') "
        "AND camouflage_component IN ('dye', 'developer') "
        "AND container_capacity_ml BETWEEN 1 AND 1000000)",
    )
    op.execute(
        """CREATE TRIGGER inventory_camouflage_volume_events_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON inventory_camouflage_volume_events
        FOR EACH STATEMENT EXECUTE FUNCTION inventory_reject_history_mutation()"""
    )


def downgrade() -> None:
    for name in (
        "ck_inventory_product_camouflage",
        "ck_inventory_product_retail_price",
    ):
        op.drop_constraint(name, "inventory_products", type_="check")
    for name in (
        "ck_inventory_operation_kind",
        "ck_inventory_operation_camouflage_reason",
        "ck_inventory_operation_sale_price_bounds",
        "ck_inventory_operation_sale_price_kind",
    ):
        op.drop_constraint(name, "inventory_operations", type_="check")
    op.create_check_constraint(
        "ck_inventory_operation_kind", "inventory_operations", old_kinds
    )
    op.drop_column("inventory_products", "container_capacity_ml")
    op.drop_column("inventory_products", "camouflage_component")
    op.drop_column("inventory_products", "camouflage_system")
    op.drop_column("inventory_products", "retail_price_import_source")
    op.drop_column("inventory_products", "retail_price_updated_at")
    op.drop_column("inventory_products", "retail_price_kopecks")
    op.drop_column("inventory_operations", "actual_sale_total_kopecks")
    op.drop_column("inventory_operations", "suggested_unit_price_kopecks")
    op.drop_index(
        "ix_camouflage_volume_package", table_name="inventory_camouflage_volume_events"
    )
    op.drop_table("inventory_camouflage_volume_events")
    op.drop_index(
        "ix_camouflage_package_stock", table_name="inventory_camouflage_packages"
    )
    op.drop_table("inventory_camouflage_packages")
