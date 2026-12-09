"""Store versioned camouflage rules, confirmed procedures and posting history.

Revision ID: 0009_camouflage_procedures
Revises: 0008_inventory_volume
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0009_camouflage_procedures"
down_revision = "0008_inventory_volume"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "inventory_camouflage_rules",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("system", sa.String(length=13), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_by_account_id", sa.Uuid(), nullable=True),
        sa.Column("head_dye_ml", sa.Integer(), nullable=False),
        sa.Column("head_developer_ml", sa.Integer(), nullable=False),
        sa.Column("beard_dye_ml", sa.Integer(), nullable=False),
        sa.Column("beard_developer_ml", sa.Integer(), nullable=False),
        sa.Column("fixed_deduction_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("reward_rate_bps", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "system IN ('american_crew', 'kondor')", name="ck_camouflage_rule_system"
        ),
        sa.CheckConstraint(
            "fixed_deduction_kopecks BETWEEN 0 AND 1000000000000 AND reward_rate_bps BETWEEN 0 AND 10000 AND head_dye_ml BETWEEN 1 AND 10000 AND head_developer_ml BETWEEN 1 AND 10000 AND beard_dye_ml BETWEEN 1 AND 10000 AND beard_developer_ml BETWEEN 1 AND 10000",
            name="ck_camouflage_rule_params",
        ),
        sa.CheckConstraint(
            "version > 0 AND (version = 1) = (published_by_account_id IS NULL)",
            name="ck_camouflage_rule_version",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "published_by_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_camouflage_rule_publisher",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
        ),
        sa.PrimaryKeyConstraint("organization_id", "system", "version"),
    )
    op.create_table(
        "inventory_camouflage_service_maps",
        sa.Column("connection_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.String(length=20), nullable=False),
        sa.Column("external_service_id", sa.String(length=64), nullable=False),
        sa.Column("system", sa.String(length=13), nullable=False),
        sa.Column("procedure_kind", sa.String(length=5), nullable=False),
        sa.Column(
            "enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("changed_by_account_id", sa.Uuid(), nullable=False),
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
            "procedure_kind IN ('head', 'beard')", name="ck_camouflage_map_kind"
        ),
        sa.CheckConstraint(
            "project_id ~ '^[1-9][0-9]{0,19}$' AND external_service_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$'",
            name="ck_camouflage_map_external_keys",
        ),
        sa.CheckConstraint(
            "system IN ('american_crew', 'kondor')", name="ck_camouflage_map_system"
        ),
        sa.ForeignKeyConstraint(
            ["changed_by_account_id"],
            ["accounts.id"],
        ),
        sa.ForeignKeyConstraint(
            ["connection_id"],
            ["dikidi_connections.id"],
        ),
        sa.PrimaryKeyConstraint("connection_id", "project_id", "external_service_id"),
    )
    op.create_table(
        "inventory_camouflage_procedures",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("occurrence_id", sa.Uuid(), nullable=False),
        sa.Column("branch_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("confirmed_by_account_id", sa.Uuid(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_digest", sa.String(length=64), nullable=False),
        sa.Column("system", sa.String(length=13), nullable=False),
        sa.Column("procedure_kind", sa.String(length=5), nullable=False),
        sa.Column("dye_product_id", sa.Uuid(), nullable=False),
        sa.Column("developer_product_id", sa.Uuid(), nullable=False),
        sa.Column("shade", sa.String(length=160), nullable=False),
        sa.Column("rule_version", sa.Integer(), nullable=False),
        sa.Column("rule_effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("dye_ml", sa.Integer(), nullable=False),
        sa.Column("developer_ml", sa.Integer(), nullable=False),
        sa.Column("fixed_deduction_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("reward_rate_bps", sa.Integer(), nullable=False),
        sa.Column("service_price_kopecks", sa.BigInteger(), nullable=True),
        sa.Column("reward_status", sa.String(length=14), nullable=False),
        sa.Column("reward_kopecks", sa.BigInteger(), nullable=True),
        sa.Column("initial_dye_packages", sa.Integer(), nullable=False),
        sa.Column("initial_developer_packages", sa.Integer(), nullable=False),
        sa.Column(
            "initial_shortages", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("dikidi_connection_id", sa.Uuid(), nullable=True),
        sa.Column("dikidi_project_id", sa.String(length=20), nullable=True),
        sa.Column("dikidi_source_id", sa.Uuid(), nullable=True),
        sa.Column("dikidi_visit_id", sa.String(length=160), nullable=True),
        sa.Column("dikidi_service_id", sa.String(length=64), nullable=True),
        sa.Column("dikidi_service_ordinal", sa.Integer(), nullable=True),
        sa.Column("dikidi_line_id", sa.Uuid(), nullable=True),
        sa.Column("dikidi_visit_revision", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "fixed_deduction_kopecks BETWEEN 0 AND 1000000000000 AND reward_rate_bps BETWEEN 0 AND 10000 AND (service_price_kopecks IS NULL OR service_price_kopecks BETWEEN 0 AND 1000000000000) AND ((reward_status = 'unknown_price' AND service_price_kopecks IS NULL AND reward_kopecks IS NULL) OR (reward_status = 'owner_decision' AND service_price_kopecks IS NOT NULL AND service_price_kopecks < fixed_deduction_kopecks AND reward_kopecks IS NULL) OR (reward_status = 'calculated' AND service_price_kopecks IS NOT NULL AND service_price_kopecks >= fixed_deduction_kopecks AND reward_kopecks IS NOT NULL AND reward_kopecks = ((service_price_kopecks - fixed_deduction_kopecks) * reward_rate_bps + 5000) / 10000))",
            name="ck_camouflage_procedure_reward",
        ),
        sa.CheckConstraint(
            "initial_dye_packages BETWEEN 0 AND 2000 "
            "AND initial_developer_packages BETWEEN 0 AND 2000",
            name="ck_camouflage_procedure_initial_opening",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(initial_shortages) = 'array'",
            name="ck_camouflage_procedure_shortages",
        ),
        sa.CheckConstraint(
            "occurred_at <= confirmed_at AND rule_effective_at <= confirmed_at AND request_digest ~ '^[a-f0-9]{64}$'",
            name="ck_camouflage_confirmation",
        ),
        sa.CheckConstraint(
            "procedure_kind IN ('head', 'beard')", name="ck_camouflage_procedure_kind"
        ),
        sa.CheckConstraint(
            "system IN ('american_crew', 'kondor')",
            name="ck_camouflage_procedure_system",
        ),
        sa.CheckConstraint(
            "(dikidi_connection_id IS NULL AND dikidi_project_id IS NULL "
            "AND dikidi_source_id IS NULL AND dikidi_service_id IS NULL "
            "AND dikidi_service_ordinal IS NULL AND dikidi_visit_id IS NULL "
            "AND dikidi_line_id IS NULL AND dikidi_visit_revision IS NULL) OR "
            "(dikidi_connection_id IS NOT NULL AND dikidi_project_id IS NOT NULL "
            "AND dikidi_source_id IS NOT NULL AND dikidi_service_id IS NOT NULL "
            "AND dikidi_service_ordinal IS NOT NULL AND dikidi_service_ordinal BETWEEN 1 AND 50 "
            "AND dikidi_visit_id IS NOT NULL AND dikidi_line_id IS NOT NULL "
            "AND dikidi_visit_revision IS NOT NULL AND dikidi_visit_revision > 0)",
            name="ck_camouflage_procedure_dikidi_ref",
        ),
        sa.CheckConstraint(
            "dye_product_id <> developer_product_id AND dye_ml BETWEEN 1 AND 10000 AND developer_ml BETWEEN 1 AND 10000",
            name="ck_camouflage_procedure_norm",
        ),
        sa.ForeignKeyConstraint(
            ["dikidi_connection_id"],
            ["dikidi_connections.id"],
        ),
        sa.ForeignKeyConstraint(
            ["dikidi_source_id", "dikidi_visit_id"],
            ["dikidi_visits.source_id", "dikidi_visits.external_id"],
            name="fk_camouflage_procedure_dikidi_visit",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "confirmed_by_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_camouflage_procedure_actor",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "developer_product_id"],
            ["inventory_products.organization_id", "inventory_products.id"],
            name="fk_camouflage_procedure_developer",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "dye_product_id"],
            ["inventory_products.organization_id", "inventory_products.id"],
            name="fk_camouflage_procedure_dye",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "employee_id", "branch_id"],
            [
                "employee_branches.organization_id",
                "employee_branches.employee_id",
                "employee_branches.branch_id",
            ],
            name="fk_camouflage_procedure_employee_branch",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "system", "rule_version"],
            [
                "inventory_camouflage_rules.organization_id",
                "inventory_camouflage_rules.system",
                "inventory_camouflage_rules.version",
            ],
            name="fk_camouflage_procedure_rule",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "dikidi_source_id",
            "dikidi_visit_id",
            "dikidi_service_id",
            "dikidi_service_ordinal",
            name="uq_camouflage_dikidi_occurrence",
        ),
        sa.UniqueConstraint(
            "organization_id", "id", name="uq_camouflage_procedure_org_id"
        ),
        sa.UniqueConstraint(
            "organization_id", "occurrence_id", name="uq_camouflage_occurrence"
        ),
    )
    op.create_index(
        "ix_camouflage_procedure_history",
        "inventory_camouflage_procedures",
        ["organization_id", "branch_id", "occurred_at"],
        unique=False,
    )
    op.create_table(
        "inventory_camouflage_postings",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("procedure_id", sa.Uuid(), nullable=False),
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("actor_account_id", sa.Uuid(), nullable=False),
        sa.Column(
            "posted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.CheckConstraint(
            "reason IS NULL OR nullif(btrim(reason), '') IS NOT NULL",
            name="ck_camouflage_posting_reason",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "actor_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_camouflage_posting_actor",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "operation_id"],
            ["inventory_operations.organization_id", "inventory_operations.id"],
            name="fk_camouflage_posting_operation",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "procedure_id"],
            [
                "inventory_camouflage_procedures.organization_id",
                "inventory_camouflage_procedures.id",
            ],
            name="fk_camouflage_posting_procedure",
        ),
        sa.PrimaryKeyConstraint("organization_id", "procedure_id"),
        sa.UniqueConstraint(
            "organization_id", "operation_id", name="uq_camouflage_posting_operation"
        ),
    )

    for table in (
        "inventory_camouflage_rules",
        "inventory_camouflage_procedures",
        "inventory_camouflage_postings",
    ):
        op.execute(
            f"""CREATE TRIGGER {table}_append_only
            BEFORE UPDATE OR DELETE OR TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION inventory_reject_history_mutation()"""
        )


def downgrade() -> None:
    op.drop_table("inventory_camouflage_postings")
    op.drop_index(
        "ix_camouflage_procedure_history", table_name="inventory_camouflage_procedures"
    )
    op.drop_table("inventory_camouflage_procedures")
    op.drop_table("inventory_camouflage_service_maps")
    op.drop_table("inventory_camouflage_rules")
