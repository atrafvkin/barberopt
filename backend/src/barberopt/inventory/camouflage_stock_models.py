"""Identified open packages and append-only volume movements."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from barberopt.db import Base
from barberopt.inventory.models import MAX_CONTAINER_CAPACITY_ML


class CamouflagePackage(Base):
    __tablename__ = "inventory_camouflage_packages"
    __table_args__ = (
        UniqueConstraint("organization_id", "id", name="uq_camouflage_package_org_id"),
        UniqueConstraint(
            "opening_operation_id",
            "opening_position",
            name="uq_camouflage_package_opening",
        ),
        ForeignKeyConstraint(
            ("organization_id", "branch_id", "location_id"),
            (
                "inventory_locations.organization_id",
                "inventory_locations.branch_id",
                "inventory_locations.id",
            ),
            name="fk_camouflage_package_location",
        ),
        ForeignKeyConstraint(
            ("organization_id", "product_id"),
            ("inventory_products.organization_id", "inventory_products.id"),
            name="fk_camouflage_package_product",
        ),
        ForeignKeyConstraint(
            ("organization_id", "opening_operation_id"),
            ("inventory_operations.organization_id", "inventory_operations.id"),
            name="fk_camouflage_package_opening",
        ),
        CheckConstraint(
            f"capacity_ml BETWEEN 1 AND {MAX_CONTAINER_CAPACITY_ML} "
            "AND remaining_ml BETWEEN 0 AND capacity_ml",
            name="ck_camouflage_package_capacity",
        ),
        CheckConstraint(
            "(closed_at IS NULL) = (remaining_ml > 0) "
            "AND (reported_empty_at IS NULL OR closed_at IS NULL)",
            name="ck_camouflage_package_state",
        ),
        CheckConstraint(
            "opening_position > 0 AND version > 0", name="ck_camouflage_package_version"
        ),
        Index(
            "ix_camouflage_package_stock",
            "organization_id",
            "branch_id",
            "product_id",
            "opened_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID]
    branch_id: Mapped[UUID]
    location_id: Mapped[UUID]
    product_id: Mapped[UUID]
    opening_operation_id: Mapped[UUID]
    opening_position: Mapped[int]
    capacity_ml: Mapped[int]
    remaining_ml: Mapped[int]
    version: Mapped[int] = mapped_column(BigInteger, default=1, server_default="1")
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reported_empty_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CamouflageVolumeEvent(Base):
    __tablename__ = "inventory_camouflage_volume_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ("organization_id", "operation_id"),
            ("inventory_operations.organization_id", "inventory_operations.id"),
            name="fk_camouflage_volume_operation",
        ),
        ForeignKeyConstraint(
            ("organization_id", "package_id"),
            (
                "inventory_camouflage_packages.organization_id",
                "inventory_camouflage_packages.id",
            ),
            name="fk_camouflage_volume_package",
        ),
        CheckConstraint(
            f"position > 0 AND (remaining_before_ml BETWEEN 0 AND {MAX_CONTAINER_CAPACITY_ML} "
            "OR remaining_before_ml IS NULL)",
            name="ck_camouflage_volume_before",
        ),
        CheckConstraint(
            f"remaining_after_ml BETWEEN 0 AND {MAX_CONTAINER_CAPACITY_ML} "
            "AND delta_ml = remaining_after_ml - coalesce(remaining_before_ml, 0)",
            name="ck_camouflage_volume_after",
        ),
        CheckConstraint(
            "(action IN ('open', 'legacy_reconcile') AND remaining_before_ml IS NULL AND delta_ml > 0) "
            "OR (action = 'procedure' AND remaining_before_ml IS NOT NULL AND delta_ml < 0) "
            "OR (action = 'correction' AND remaining_before_ml IS NOT NULL) "
            "OR (action = 'reported_empty' AND remaining_before_ml IS NOT NULL AND delta_ml = 0)",
            name="ck_camouflage_volume_action",
        ),
        Index("ix_camouflage_volume_package", "organization_id", "package_id"),
    )

    operation_id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[UUID]
    package_id: Mapped[UUID]
    action: Mapped[str] = mapped_column(String(24))
    delta_ml: Mapped[int]
    remaining_before_ml: Mapped[int | None]
    remaining_after_ml: Mapped[int]
