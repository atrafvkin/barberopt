from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    field_validator,
    model_validator,
)

from barberopt.inventory.models import (
    MAX_CONTAINER_CAPACITY_ML,
    MAX_PURCHASE_FACTOR,
    MAX_QUANTITY,
    MAX_RECENT_MINUTES,
    MAX_RETAIL_PRICE_KOPECKS,
    normalize_label,
)

type Purpose = Literal["sale", "work", "both"]
type LocationKind = Literal["closed", "common", "chair"]
type ArchiveFilter = Literal["active", "archived", "all"]
type CatalogSort = Literal["name", "-name", "created", "-created"]
type AdminCapability = Literal["receipt", "move", "transfer", "count"]
type CamouflageSystem = Literal["american_crew", "kondor"]
type CamouflageComponent = Literal["dye", "developer"]

CATALOG_SOURCE_ATTRIBUTE = "catalog_import_source"
CAMOUFLAGE_FIELDS = (
    "camouflage_system",
    "camouflage_component",
    "container_capacity_ml",
)
MANAGED_PRODUCT_FIELDS = {"retail_price_kopecks", *CAMOUFLAGE_FIELDS}


def _validate_text(value: str) -> str:
    if "\x00" in value or not normalize_label(value):
        raise ValueError("invalid text")
    return value


Name = Annotated[
    str, Field(min_length=1, max_length=160), AfterValidator(_validate_text)
]
Unit = Annotated[
    str, Field(min_length=1, max_length=40), AfterValidator(_validate_text)
]
Label = Annotated[
    str, Field(min_length=1, max_length=120), AfterValidator(_validate_text)
]
OriginalName = Annotated[
    str, Field(min_length=1, max_length=250), AfterValidator(_validate_text)
]
Description = Annotated[
    str, Field(min_length=1, max_length=1000), AfterValidator(_validate_text)
]
Barcode = Annotated[
    str, Field(min_length=1, max_length=80), AfterValidator(_validate_text)
]
Quantity = Annotated[int, Field(strict=True, ge=0, le=MAX_QUANTITY)]
RecentMinutes = Annotated[int, Field(strict=True, ge=1, le=MAX_RECENT_MINUTES)]


class InventoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class NameInput(InventoryInput):
    name: Name


class ProductCreate(InventoryInput):
    category_id: UUID
    name: Name
    original_name: OriginalName | None = None
    brand: Name | None = None
    description: Description | None = None
    attributes: dict[Name, OriginalName] = Field(default_factory=dict, max_length=32)
    packaging: Label | None = None
    variant: Name | None = None
    stock_unit: Unit
    purpose: Purpose
    purchase_unit: Unit | None = None
    purchase_factor: Annotated[
        int, Field(strict=True, ge=1, le=MAX_PURCHASE_FACTOR)
    ] = 1
    manufacturer_sku: Label | None = None
    barcode: Barcode | None = None
    manufacturer_url: HttpUrl | None = None
    retail_price_kopecks: (
        Annotated[int, Field(strict=True, ge=0, le=MAX_RETAIL_PRICE_KOPECKS)] | None
    ) = None
    camouflage_system: CamouflageSystem | None = None
    camouflage_component: CamouflageComponent | None = None
    container_capacity_ml: (
        Annotated[int, Field(strict=True, ge=1, le=MAX_CONTAINER_CAPACITY_ML)] | None
    ) = None
    duplicate_confirmation: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None = (
        None
    )

    @field_validator("attributes")
    @classmethod
    def reject_import_source(cls, value: dict[str, str]) -> dict[str, str]:
        if CATALOG_SOURCE_ATTRIBUTE in value:
            raise ValueError("reserved product attribute")
        return value

    @model_validator(mode="after")
    def validate_units(self) -> "ProductCreate":
        if self.purchase_factor != 1 and (
            self.purchase_unit is None
            or normalize_label(self.purchase_unit) == normalize_label(self.stock_unit)
        ):
            raise ValueError("conversion requires a distinct purchase unit")
        supplied = self.model_fields_set.intersection(CAMOUFLAGE_FIELDS)
        if supplied and (
            len(supplied) != len(CAMOUFLAGE_FIELDS)
            or sum(getattr(self, name) is not None for name in CAMOUFLAGE_FIELDS)
            not in {0, 3}
        ):
            raise ValueError(
                "camouflage system, component and capacity must be set together"
            )
        return self


class LocationCreate(NameInput):
    kind: LocationKind = "chair"


class StockPolicyInput(InventoryInput):
    minimum_quantity: Quantity | None = None
    target_quantity: Quantity | None = None


class BranchSettingsInput(InventoryInput):
    recent_restock_minutes: RecentMinutes | None = None


class ChairPreferenceInput(InventoryInput):
    location_id: UUID | None


class AdminGrantsInput(InventoryInput):
    capabilities: set[AdminCapability] = Field(max_length=4)


class CategoryView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    archived_at: datetime | None


class ProductView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    category_id: UUID
    name: str
    original_name: str | None
    brand: str | None
    description: str | None
    attributes: dict[str, str]
    packaging: str | None
    variant: str | None
    stock_unit: str
    purpose: Purpose
    purchase_unit: str | None
    purchase_factor: int
    manufacturer_sku: str | None
    barcode: str | None
    manufacturer_url: str | None
    retail_price_kopecks: int | None
    retail_price_updated_at: datetime | None
    retail_price_import_source: str | None
    camouflage_system: CamouflageSystem | None
    camouflage_component: CamouflageComponent | None
    container_capacity_ml: int | None
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @field_validator("attributes", mode="before")
    @classmethod
    def public_attributes(
        cls, value: dict[str, str | list[str]]
    ) -> dict[str, str | list[str]]:
        return {
            key: entry
            for key, entry in value.items()
            if key != CATALOG_SOURCE_ATTRIBUTE
        }


class ProductPage(BaseModel):
    items: list[ProductView]
    total: int
    offset: int
    limit: int


class DuplicateCandidate(BaseModel):
    id: UUID
    name: str
    brand: str | None
    packaging: str | None
    variant: str | None
    manufacturer_sku: str | None
    barcode: str | None
    archived_at: datetime | None
    reasons: list[Literal["name", "manufacturer_sku", "barcode"]]


class DuplicatePreview(BaseModel):
    candidates: list[DuplicateCandidate]
    total: int
    confirmation: str | None


class LocationView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    branch_id: UUID
    kind: LocationKind
    name: str
    archived_at: datetime | None


class ChairPreferenceView(BaseModel):
    branch_id: UUID
    employee_id: UUID
    location_id: UUID | None


class BranchSettingsView(BranchSettingsInput):
    branch_id: UUID


class StockPolicyView(StockPolicyInput):
    branch_id: UUID
    product_id: UUID


class AdminGrantsView(BaseModel):
    branch_id: UUID
    account_id: UUID
    capabilities: list[AdminCapability]
