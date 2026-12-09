"""Organization-wide categories, products and explicit duplicate confirmation."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import and_, exists, false, func, or_, select, true
from sqlalchemy.orm import Session

from barberopt.errors import APIError
from barberopt.inventory.access import lock_inventory
from barberopt.inventory.camouflage_procedure_models import (
    InventoryCamouflagePosting,
    InventoryCamouflageProcedure,
)
from barberopt.inventory.catalog_schemas import (
    CAMOUFLAGE_FIELDS,
    CATALOG_SOURCE_ATTRIBUTE,
    ArchiveFilter,
    CatalogSort,
    DuplicateCandidate,
    DuplicatePreview,
    NameInput,
    ProductCreate,
    ProductPage,
    ProductView,
    Purpose,
)
from barberopt.inventory.models import (
    InventoryBalance,
    InventoryCategory,
    InventoryLocation,
    InventoryMovement,
    InventoryProduct,
    normalize_label,
)

DUPLICATE_PREVIEW_LIMIT = 50
_CORRELATION_FIELDS = {
    "normalized_name": "name",
    "normalized_brand": "brand",
    "normalized_packaging": "packaging",
    "normalized_variant": "variant",
    "normalized_sku": "manufacturer_sku",
    "normalized_barcode": "barcode",
}


def _category(
    session: Session, organization_id: UUID, category_id: UUID, *, active: bool = False
) -> InventoryCategory:
    category = session.scalar(
        select(InventoryCategory).where(
            InventoryCategory.organization_id == organization_id,
            InventoryCategory.id == category_id,
        )
    )
    if category is None:
        raise APIError(404, "category_unavailable", "категория недоступна")
    if active and category.archived_at is not None:
        raise APIError(409, "category_archived", "категория в архиве")
    return category


def categories(
    session: Session, organization_id: UUID, state: ArchiveFilter
) -> list[InventoryCategory]:
    statement = select(InventoryCategory).where(
        InventoryCategory.organization_id == organization_id
    )
    if state != "all":
        statement = statement.where(
            InventoryCategory.archived_at.is_not(None)
            if state == "archived"
            else InventoryCategory.archived_at.is_(None)
        )
    return list(
        session.scalars(
            statement.order_by(InventoryCategory.normalized_name, InventoryCategory.id)
        )
    )


def _set_category_name(
    session: Session, category: InventoryCategory, name: str
) -> None:
    original = NameInput(name=name).name
    normalized = normalize_label(original)
    if (
        session.scalar(
            select(InventoryCategory.id).where(
                InventoryCategory.organization_id == category.organization_id,
                InventoryCategory.normalized_name == normalized,
                InventoryCategory.id != category.id if category.id else true(),
            )
        )
        is not None
    ):
        raise APIError(
            409, "category_name_conflict", "категория с таким названием уже существует"
        )
    category.name = original
    category.normalized_name = normalized


def create_category(
    session: Session, *, organization_id: UUID, name: str
) -> InventoryCategory:
    lock_inventory(session, organization_id)
    category = InventoryCategory(organization_id=organization_id)
    _set_category_name(session, category, name)
    session.add(category)
    session.flush()
    return category


def rename_category(
    session: Session, *, organization_id: UUID, category_id: UUID, name: str
) -> InventoryCategory:
    lock_inventory(session, organization_id)
    category = _category(session, organization_id, category_id, active=True)
    _set_category_name(session, category, name)
    session.flush()
    return category


def archive_category(
    session: Session, *, organization_id: UUID, category_id: UUID
) -> InventoryCategory:
    lock_inventory(session, organization_id)
    category = _category(session, organization_id, category_id)
    if category.archived_at is not None:
        return category
    if session.scalar(
        select(
            exists().where(
                InventoryProduct.organization_id == organization_id,
                InventoryProduct.category_id == category.id,
                InventoryProduct.archived_at.is_(None),
            )
        )
    ):
        raise APIError(
            409, "category_has_active_products", "в категории есть действующие товары"
        )
    category.archived_at = datetime.now(UTC)
    session.flush()
    return category


def get_product(
    session: Session, *, organization_id: UUID, product_id: UUID, active: bool = False
) -> InventoryProduct:
    product = session.scalar(
        select(InventoryProduct).where(
            InventoryProduct.organization_id == organization_id,
            InventoryProduct.id == product_id,
        )
    )
    if product is None:
        raise APIError(404, "product_unavailable", "товар недоступен")
    if active and product.archived_at is not None:
        raise APIError(409, "product_archived", "товар в архиве")
    return product


def _product_values(product: ProductCreate) -> dict:
    values = product.model_dump(
        mode="json", exclude={"duplicate_confirmation", "category_id"}
    )
    values["category_id"] = product.category_id
    for column, attribute in _CORRELATION_FIELDS.items():
        source = values[attribute]
        values[column] = normalize_label(source) if source is not None else None
    return values


def _compatible(column, candidate: str | None):
    return true() if candidate is None else or_(column.is_(None), column == candidate)


def preview_duplicates(
    session: Session,
    *,
    organization_id: UUID,
    product: ProductCreate,
    exclude_id: UUID | None = None,
) -> DuplicatePreview:
    values = _product_values(product)
    same_brand = _compatible(
        InventoryProduct.normalized_brand, values["normalized_brand"]
    )
    same_pack = _compatible(
        InventoryProduct.normalized_packaging, values["normalized_packaging"]
    )
    same_variant = _compatible(
        InventoryProduct.normalized_variant, values["normalized_variant"]
    )
    name = and_(
        InventoryProduct.normalized_name == values["normalized_name"],
        same_brand,
        same_pack,
        same_variant,
    )
    sku = (
        and_(InventoryProduct.normalized_sku == values["normalized_sku"], same_brand)
        if values["normalized_sku"] is not None
        else false()
    )
    barcode = (
        InventoryProduct.normalized_barcode == values["normalized_barcode"]
        if values["normalized_barcode"] is not None
        else false()
    )
    filters = [
        InventoryProduct.organization_id == organization_id,
        or_(name, sku, barcode),
    ]
    if exclude_id is not None:
        filters.append(InventoryProduct.id != exclude_id)
    total = (
        session.scalar(
            select(func.count()).select_from(InventoryProduct).where(*filters)
        )
        or 0
    )
    if not total:
        return DuplicatePreview(candidates=[], total=0, confirmation=None)
    matches = session.execute(
        select(InventoryProduct, name, sku, barcode)
        .where(*filters)
        .order_by(InventoryProduct.id)
        .limit(DUPLICATE_PREVIEW_LIMIT)
    )
    candidates = [
        DuplicateCandidate(
            id=found.id,
            name=found.name,
            brand=found.brand,
            packaging=found.packaging,
            variant=found.variant,
            manufacturer_sku=found.manufacturer_sku,
            barcode=found.barcode,
            archived_at=found.archived_at,
            reasons=[
                reason
                for reason, matched in (
                    ("name", name_match),
                    ("manufacturer_sku", sku_match),
                    ("barcode", barcode_match),
                )
                if matched
            ],
        )
        for found, name_match, sku_match, barcode_match in matches
    ]
    material = {
        "organization_id": str(organization_id),
        "exclude_id": str(exclude_id) if exclude_id is not None else None,
        "input": product.model_dump(mode="json", exclude={"duplicate_confirmation"}),
        "total": total,
        "candidates": [candidate.model_dump(mode="json") for candidate in candidates],
    }
    confirmation = sha256(
        json.dumps(material, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return DuplicatePreview(
        candidates=candidates, total=total, confirmation=confirmation
    )


def _confirm_possible_duplicates(
    session: Session,
    organization_id: UUID,
    product: ProductCreate,
    exclude_id: UUID | None = None,
) -> None:
    preview = preview_duplicates(
        session, organization_id=organization_id, product=product, exclude_id=exclude_id
    )
    if preview.confirmation != product.duplicate_confirmation:
        raise APIError(
            409,
            "possible_duplicate",
            "проверьте возможные дубли и подтвердите отдельную позицию",
            details=preview.model_dump(mode="json"),
        )


def record_initial_retail_price(
    item: InventoryProduct, *, price: int | None, source: str | None
) -> bool:
    if price is None or item.retail_price_updated_at is not None:
        return False
    item.retail_price_kopecks = price
    item.retail_price_updated_at = datetime.now(UTC)
    item.retail_price_import_source = source
    return True


def create_product(
    session: Session,
    *,
    organization_id: UUID,
    product: ProductCreate,
    catalog_source: str | None = None,
    price_source: str | None = None,
) -> InventoryProduct:
    lock_inventory(session, organization_id)
    _category(session, organization_id, product.category_id, active=True)
    _confirm_possible_duplicates(session, organization_id, product)
    values = _product_values(product)
    price = values.pop("retail_price_kopecks")
    if catalog_source is not None:
        values["attributes"][CATALOG_SOURCE_ATTRIBUTE] = [catalog_source]
    item = InventoryProduct(organization_id=organization_id, **values)
    record_initial_retail_price(item, price=price, source=price_source)
    if price is None and "retail_price_kopecks" in product.model_fields_set:
        item.retail_price_updated_at = datetime.now(UTC)
    session.add(item)
    session.flush()
    return item


def _has_movement(session: Session, item: InventoryProduct) -> bool:
    return bool(
        session.scalar(
            select(
                exists().where(
                    InventoryMovement.organization_id == item.organization_id,
                    InventoryMovement.product_id == item.id,
                )
            )
        )
    )


def _check_camouflage_change(
    session: Session, item: InventoryProduct, product: ProductCreate
) -> None:
    if not any(
        getattr(item, name) != getattr(product, name) for name in CAMOUFLAGE_FIELDS
    ):
        return
    if item.camouflage_system is not None and _has_movement(session, item):
        raise APIError(
            409,
            "camouflage_product_locked",
            "систему, компонент и объём нельзя изменить после складских движений",
        )
    if product.camouflage_system is not None and session.scalar(
        select(
            exists().where(
                InventoryBalance.organization_id == item.organization_id,
                InventoryBalance.product_id == item.id,
                InventoryBalance.quantity > 0,
                InventoryBalance.location_id == InventoryLocation.id,
                InventoryLocation.organization_id == item.organization_id,
                InventoryLocation.kind == "chair",
            )
        )
    ):
        raise APIError(
            409,
            "camouflage_stock_at_chair",
            "перед настройкой учтите остаток этого товара вне кресел",
        )


def update_product(
    session: Session, *, organization_id: UUID, product_id: UUID, product: ProductCreate
) -> InventoryProduct:
    lock_inventory(session, organization_id)
    item = get_product(
        session, organization_id=organization_id, product_id=product_id, active=True
    )
    if normalize_label(item.stock_unit) != normalize_label(product.stock_unit) and (
        session.scalar(
            select(
                exists().where(
                    InventoryBalance.organization_id == organization_id,
                    InventoryBalance.product_id == item.id,
                )
            )
        )
        or _has_movement(session, item)
    ):
        raise APIError(
            409,
            "stock_unit_locked",
            "складскую единицу нельзя изменить после учёта запасов",
        )
    if (
        item.purpose != "sale"
        and product.purpose == "sale"
        and session.scalar(
            select(
                exists().where(
                    InventoryBalance.organization_id == organization_id,
                    InventoryBalance.product_id == item.id,
                    InventoryBalance.quantity > 0,
                    InventoryBalance.location_id == InventoryLocation.id,
                    InventoryLocation.organization_id == organization_id,
                    InventoryLocation.kind != "closed",
                )
            )
        )
    ):
        raise APIError(409, "product_in_use", "товар ещё числится в работе")
    _category(session, organization_id, product.category_id, active=True)
    values = _product_values(product)
    price = values.pop("retail_price_kopecks")
    if "camouflage_system" in product.model_fields_set:
        _check_camouflage_change(session, item, product)
    else:
        for field in CAMOUFLAGE_FIELDS:
            values.pop(field)
    if any(getattr(item, column) != values[column] for column in _CORRELATION_FIELDS):
        _confirm_possible_duplicates(
            session, organization_id, product, exclude_id=item.id
        )
    origin = item.attributes.get(CATALOG_SOURCE_ATTRIBUTE)
    if origin is not None:
        values["attributes"][CATALOG_SOURCE_ATTRIBUTE] = origin
    if "retail_price_kopecks" in product.model_fields_set and (
        price != item.retail_price_kopecks or item.retail_price_updated_at is None
    ):
        item.retail_price_kopecks = price
        item.retail_price_updated_at = datetime.now(UTC)
    for key, value in values.items():
        setattr(item, key, value)
    session.flush()
    return item


def archive_product(
    session: Session, *, organization_id: UUID, product_id: UUID
) -> InventoryProduct:
    lock_inventory(session, organization_id)
    item = get_product(session, organization_id=organization_id, product_id=product_id)
    if item.archived_at is not None:
        return item
    if session.scalar(
        select(
            exists().where(
                InventoryBalance.organization_id == organization_id,
                InventoryBalance.product_id == item.id,
                InventoryBalance.quantity > 0,
            )
        )
    ):
        raise APIError(
            409, "product_has_stock", "сначала учитывайте оставшийся запас товара"
        )
    pending = (
        select(InventoryCamouflageProcedure.id)
        .outerjoin(InventoryCamouflagePosting)
        .where(
            InventoryCamouflageProcedure.organization_id == organization_id,
            or_(
                InventoryCamouflageProcedure.dye_product_id == item.id,
                InventoryCamouflageProcedure.developer_product_id == item.id,
            ),
            InventoryCamouflagePosting.operation_id.is_(None),
        )
    )
    if session.scalar(select(pending.exists())):
        raise APIError(
            409,
            "product_has_pending_camouflage",
            "сначала завершите складскую сверку камуфляжа с этим товаром",
        )
    item.archived_at = datetime.now(UTC)
    session.flush()
    return item


def list_products(
    session: Session,
    *,
    organization_id: UUID,
    category_id: UUID | None,
    purpose: Purpose | None,
    state: ArchiveFilter,
    query: str | None,
    sort: CatalogSort,
    limit: int,
    offset: int,
) -> ProductPage:
    filters = [InventoryProduct.organization_id == organization_id]
    if category_id is not None:
        filters.append(InventoryProduct.category_id == category_id)
    if purpose is not None:
        filters.append(InventoryProduct.purpose.in_({purpose, "both"}))
    if state != "all":
        filters.append(
            InventoryProduct.archived_at.is_not(None)
            if state == "archived"
            else InventoryProduct.archived_at.is_(None)
        )
    if query is not None and (needle := normalize_label(query)):
        if "\x00" in needle:
            raise APIError(422, "invalid_search", "проверьте строку поиска")
        filters.append(
            or_(
                *(
                    field.contains(needle, autoescape=True)
                    for field in (
                        InventoryProduct.normalized_name,
                        InventoryProduct.normalized_brand,
                        InventoryProduct.normalized_sku,
                        InventoryProduct.normalized_barcode,
                    )
                )
            )
        )
    ordering = {
        "name": InventoryProduct.normalized_name.asc(),
        "-name": InventoryProduct.normalized_name.desc(),
        "created": InventoryProduct.created_at.asc(),
        "-created": InventoryProduct.created_at.desc(),
    }[sort]
    total = (
        session.scalar(
            select(func.count()).select_from(InventoryProduct).where(*filters)
        )
        or 0
    )
    rows = session.scalars(
        select(InventoryProduct)
        .where(*filters)
        .order_by(ordering, InventoryProduct.id)
        .offset(offset)
        .limit(limit)
    )
    return ProductPage(
        items=[ProductView.model_validate(row) for row in rows],
        total=total,
        offset=offset,
        limit=limit,
    )
