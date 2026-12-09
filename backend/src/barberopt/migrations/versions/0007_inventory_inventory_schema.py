"""Add scoped inventory configuration, stock balances and movement history."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007_inventory"
down_revision = "0006_dikidi_excel_aliases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "inventory_categories",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("normalized_name", sa.Text(), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id", "id", name="uq_inventory_category_org_id"
        ),
        sa.UniqueConstraint(
            "organization_id", "normalized_name", name="uq_inventory_category_org_name"
        ),
    )
    op.create_table(
        "inventory_branch_settings",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("branch_id", sa.Uuid(), nullable=False),
        sa.Column("recent_restock_minutes", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "recent_restock_minutes BETWEEN 1 AND 1440",
            name="ck_inventory_settings_recent_minutes",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "branch_id"],
            ["branches.organization_id", "branches.id"],
            name="fk_inventory_settings_branch",
        ),
        sa.PrimaryKeyConstraint("organization_id", "branch_id"),
    )
    op.create_table(
        "inventory_locations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("branch_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("normalized_name", sa.Text(), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('closed', 'common', 'chair')", name="ck_inventory_location_kind"
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "branch_id"],
            ["branches.organization_id", "branches.id"],
            name="fk_inventory_location_branch",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id", "branch_id", "id", name="uq_inventory_location_scope_id"
        ),
    )
    op.create_index(
        "uq_inventory_location_active_default",
        "inventory_locations",
        ["organization_id", "branch_id", "kind"],
        unique=True,
        postgresql_where=sa.text(
            "archived_at IS NULL AND kind IN ('closed', 'common')"
        ),
    )
    op.create_index(
        "uq_inventory_location_active_name",
        "inventory_locations",
        ["organization_id", "branch_id", "normalized_name"],
        unique=True,
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.create_table(
        "inventory_products",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("category_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("normalized_name", sa.Text(), nullable=False),
        sa.Column("original_name", sa.String(length=250), nullable=True),
        sa.Column("brand", sa.String(length=160), nullable=True),
        sa.Column("normalized_brand", sa.Text(), nullable=True),
        sa.Column("description", sa.String(length=1000), nullable=True),
        sa.Column(
            "attributes",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("packaging", sa.String(length=120), nullable=True),
        sa.Column("normalized_packaging", sa.Text(), nullable=True),
        sa.Column("variant", sa.String(length=160), nullable=True),
        sa.Column("normalized_variant", sa.Text(), nullable=True),
        sa.Column("stock_unit", sa.String(length=40), nullable=False),
        sa.Column("purpose", sa.String(length=8), nullable=False),
        sa.Column("purchase_unit", sa.String(length=40), nullable=True),
        sa.Column("purchase_factor", sa.Integer(), server_default="1", nullable=False),
        sa.Column("manufacturer_sku", sa.String(length=120), nullable=True),
        sa.Column("normalized_sku", sa.Text(), nullable=True),
        sa.Column("barcode", sa.String(length=80), nullable=True),
        sa.Column("normalized_barcode", sa.Text(), nullable=True),
        sa.Column("manufacturer_url", sa.String(length=2048), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "purpose IN ('sale', 'work', 'both')", name="ck_inventory_product_purpose"
        ),
        sa.CheckConstraint(
            "purchase_factor BETWEEN 1 AND 1000000 AND (purchase_factor = 1 OR (purchase_unit IS NOT NULL AND purchase_unit <> stock_unit))",
            name="ck_inventory_product_purchase_factor",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "category_id"],
            ["inventory_categories.organization_id", "inventory_categories.id"],
            name="fk_inventory_product_category",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id", "id", name="uq_inventory_product_org_id"
        ),
    )
    op.create_index(
        "ix_inventory_product_barcode",
        "inventory_products",
        ["organization_id", "normalized_barcode"],
        unique=False,
    )
    op.create_index(
        "ix_inventory_product_category",
        "inventory_products",
        ["organization_id", "category_id"],
        unique=False,
    )
    op.create_index(
        "ix_inventory_product_name",
        "inventory_products",
        ["organization_id", "normalized_name"],
        unique=False,
    )
    op.create_index(
        "ix_inventory_product_sku",
        "inventory_products",
        ["organization_id", "normalized_sku"],
        unique=False,
    )
    op.create_table(
        "inventory_balances",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("branch_id", sa.Uuid(), nullable=False),
        sa.Column("location_id", sa.Uuid(), nullable=False),
        sa.Column("product_id", sa.Uuid(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("version", sa.BigInteger(), server_default="1", nullable=False),
        sa.CheckConstraint(
            "quantity BETWEEN 0 AND 1000000000", name="ck_inventory_balance_quantity"
        ),
        sa.CheckConstraint("version > 0", name="ck_inventory_balance_version"),
        sa.ForeignKeyConstraint(
            ["organization_id", "branch_id", "location_id"],
            [
                "inventory_locations.organization_id",
                "inventory_locations.branch_id",
                "inventory_locations.id",
            ],
            name="fk_inventory_balance_location",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "product_id"],
            ["inventory_products.organization_id", "inventory_products.id"],
            name="fk_inventory_balance_product",
        ),
        sa.PrimaryKeyConstraint(
            "organization_id", "branch_id", "location_id", "product_id"
        ),
    )
    op.create_index(
        "ix_inventory_balance_product",
        "inventory_balances",
        ["organization_id", "product_id"],
        unique=False,
    )
    op.create_table(
        "inventory_chair_preferences",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("branch_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("location_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "branch_id", "location_id"],
            [
                "inventory_locations.organization_id",
                "inventory_locations.branch_id",
                "inventory_locations.id",
            ],
            name="fk_inventory_preference_location",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "employee_id", "branch_id"],
            [
                "employee_branches.organization_id",
                "employee_branches.employee_id",
                "employee_branches.branch_id",
            ],
            name="fk_inventory_preference_employee_branch",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("organization_id", "branch_id", "employee_id"),
    )
    op.create_table(
        "inventory_operations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("actor_account_id", sa.Uuid(), nullable=False),
        sa.Column("actor_employee_id", sa.Uuid(), nullable=True),
        sa.Column("seller_employee_id", sa.Uuid(), nullable=True),
        sa.Column("seller_branch_id", sa.Uuid(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_digest", sa.String(length=64), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column("comment", sa.String(length=500), nullable=True),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(seller_employee_id IS NULL) = (seller_branch_id IS NULL) AND (kind = 'sale') = (seller_employee_id IS NOT NULL)",
            name="ck_inventory_operation_seller",
        ),
        sa.CheckConstraint(
            "kind <> 'count' OR nullif(btrim(reason), '') IS NOT NULL",
            name="ck_inventory_operation_count_reason",
        ),
        sa.CheckConstraint(
            "kind IN ('receipt', 'issue', 'replace', 'finish', 'move', 'transfer', 'sale', 'count', 'opening')",
            name="ck_inventory_operation_kind",
        ),
        sa.CheckConstraint(
            "length(idempotency_key) > 0 AND length(request_digest) = 64",
            name="ck_inventory_operation_request",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "actor_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_inventory_operation_account",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "actor_employee_id"],
            ["employees.organization_id", "employees.id"],
            name="fk_inventory_operation_employee",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "seller_employee_id", "seller_branch_id"],
            [
                "employee_branches.organization_id",
                "employee_branches.employee_id",
                "employee_branches.branch_id",
            ],
            name="fk_inventory_operation_seller",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id", "id", name="uq_inventory_operation_org_id"
        ),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_inventory_operation_idempotency",
        ),
    )
    op.create_index(
        "ix_inventory_operation_period",
        "inventory_operations",
        ["organization_id", "occurred_at"],
        unique=False,
    )
    op.create_index(
        "ix_inventory_operation_seller",
        "inventory_operations",
        ["organization_id", "seller_employee_id", "occurred_at"],
        unique=False,
    )
    op.create_table(
        "inventory_stock_policies",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("branch_id", sa.Uuid(), nullable=False),
        sa.Column("product_id", sa.Uuid(), nullable=False),
        sa.Column("minimum_quantity", sa.Integer(), nullable=True),
        sa.Column("target_quantity", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "minimum_quantity BETWEEN 0 AND 1000000000",
            name="ck_inventory_policy_minimum",
        ),
        sa.CheckConstraint(
            "target_quantity BETWEEN 0 AND 1000000000",
            name="ck_inventory_policy_target",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "branch_id"],
            ["branches.organization_id", "branches.id"],
            name="fk_inventory_policy_branch",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "product_id"],
            ["inventory_products.organization_id", "inventory_products.id"],
            name="fk_inventory_policy_product",
        ),
        sa.PrimaryKeyConstraint("organization_id", "branch_id", "product_id"),
    )
    op.create_table(
        "inventory_admin_grants",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("branch_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("capability", sa.String(length=24), nullable=False),
        sa.CheckConstraint(
            "capability IN ('receipt', 'move', 'transfer', 'count')",
            name="ck_inventory_grant_capability",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "account_id", "branch_id"],
            [
                "account_branches.organization_id",
                "account_branches.account_id",
                "account_branches.branch_id",
            ],
            name="fk_inventory_grant_account_branch",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "organization_id", "branch_id", "account_id", "capability"
        ),
    )
    op.create_table(
        "inventory_movements",
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("branch_id", sa.Uuid(), nullable=False),
        sa.Column("location_id", sa.Uuid(), nullable=False),
        sa.Column("product_id", sa.Uuid(), nullable=False),
        sa.Column("quantity_delta", sa.Integer(), nullable=False),
        sa.Column("part", sa.String(length=24), nullable=False),
        sa.Column("quantity_before", sa.Integer(), nullable=True),
        sa.Column("quantity_after", sa.Integer(), nullable=False),
        sa.Column("receipt_input_quantity", sa.Integer(), nullable=True),
        sa.Column("receipt_input_unit", sa.String(length=40), nullable=True),
        sa.Column("receipt_factor", sa.Integer(), nullable=True),
        sa.Column("comment", sa.String(length=500), nullable=True),
        sa.CheckConstraint(
            "(part IN ('receipt', 'issue_in', 'move_in', 'transfer_in') AND quantity_delta > 0) OR (part IN ('issue_out', 'consume', 'move_out', 'transfer_out', 'sale') AND quantity_delta < 0) OR part IN ('count', 'opening')",
            name="ck_inventory_movement_part",
        ),
        sa.CheckConstraint(
            "(receipt_input_quantity IS NULL AND receipt_input_unit IS NULL AND receipt_factor IS NULL) OR (receipt_input_quantity BETWEEN 1 AND 1000000000 AND receipt_input_quantity IS NOT NULL AND receipt_input_unit IS NOT NULL AND receipt_factor BETWEEN 1 AND 1000000 AND receipt_factor IS NOT NULL AND quantity_delta = CAST(receipt_input_quantity AS BIGINT) * receipt_factor)",
            name="ck_inventory_movement_receipt",
        ),
        sa.CheckConstraint("position >= 0", name="ck_inventory_movement_position"),
        sa.CheckConstraint(
            "quantity_after BETWEEN 0 AND 1000000000 AND quantity_after = CAST(coalesce(quantity_before, 0) AS BIGINT) + quantity_delta",
            name="ck_inventory_movement_after",
        ),
        sa.CheckConstraint(
            "quantity_before BETWEEN 0 AND 1000000000 OR quantity_before IS NULL",
            name="ck_inventory_movement_before",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "branch_id", "location_id"],
            [
                "inventory_locations.organization_id",
                "inventory_locations.branch_id",
                "inventory_locations.id",
            ],
            name="fk_inventory_movement_location",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "operation_id"],
            ["inventory_operations.organization_id", "inventory_operations.id"],
            name="fk_inventory_movement_operation",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "product_id"],
            ["inventory_products.organization_id", "inventory_products.id"],
            name="fk_inventory_movement_product",
        ),
        sa.PrimaryKeyConstraint("operation_id", "position"),
    )
    op.create_index(
        "ix_inventory_movement_location",
        "inventory_movements",
        ["organization_id", "branch_id", "location_id", "product_id"],
        unique=False,
    )
    op.create_index(
        "ix_inventory_movement_product",
        "inventory_movements",
        ["organization_id", "product_id"],
        unique=False,
    )
    op.execute(
        """CREATE FUNCTION inventory_reject_history_mutation() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            RAISE EXCEPTION 'inventory history is append-only'
                USING ERRCODE = 'check_violation';
        END;
        $$"""
    )
    for table in ("inventory_operations", "inventory_movements"):
        op.execute(
            f"""CREATE TRIGGER {table}_append_only
            BEFORE UPDATE OR DELETE OR TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION inventory_reject_history_mutation()"""
        )
    op.execute(
        """INSERT INTO inventory_locations
            (id, organization_id, branch_id, kind, name, normalized_name)
        SELECT gen_random_uuid(), branches.organization_id, branches.id,
               defaults.kind, defaults.name, defaults.normalized_name
        FROM branches
        CROSS JOIN (VALUES
            ('closed', 'Закрытый склад', 'закрытый склад'),
            ('common', 'Общая зона', 'общая зона')
        ) AS defaults(kind, name, normalized_name)"""
    )


def downgrade() -> None:
    op.drop_index("ix_inventory_movement_product", table_name="inventory_movements")
    op.drop_index("ix_inventory_movement_location", table_name="inventory_movements")
    op.drop_table("inventory_movements")
    op.drop_table("inventory_admin_grants")
    op.drop_table("inventory_stock_policies")
    op.drop_index("ix_inventory_operation_seller", table_name="inventory_operations")
    op.drop_index("ix_inventory_operation_period", table_name="inventory_operations")
    op.drop_table("inventory_operations")
    op.execute("DROP FUNCTION IF EXISTS inventory_reject_history_mutation()")
    op.drop_table("inventory_chair_preferences")
    op.drop_index("ix_inventory_balance_product", table_name="inventory_balances")
    op.drop_table("inventory_balances")
    op.drop_index("ix_inventory_product_sku", table_name="inventory_products")
    op.drop_index("ix_inventory_product_name", table_name="inventory_products")
    op.drop_index("ix_inventory_product_category", table_name="inventory_products")
    op.drop_index("ix_inventory_product_barcode", table_name="inventory_products")
    op.drop_table("inventory_products")
    op.drop_index(
        "uq_inventory_location_active_name",
        table_name="inventory_locations",
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.drop_index(
        "uq_inventory_location_active_default",
        table_name="inventory_locations",
        postgresql_where=sa.text(
            "archived_at IS NULL AND kind IN ('closed', 'common')"
        ),
    )
    op.drop_table("inventory_locations")
    op.drop_table("inventory_branch_settings")
    op.drop_table("inventory_categories")
