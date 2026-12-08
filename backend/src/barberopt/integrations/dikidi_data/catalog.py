"""Classify service labels and allow scope-specific confirmed category rules."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from barberopt.integrations.dikidi_data.contracts import ServiceCategory
from barberopt.integrations.dikidi_data.models import DikidiCategoryRule
from barberopt.integrations.dikidi_data.normalize import (
    InvalidObservation,
    identifier,
    text,
)

CATEGORIES = {
    "haircut",
    "beard",
    "head_camouflage",
    "beard_camouflage",
    "combo",
    "other",
}


def category_key(name: str) -> str:
    return "name:" + text(name).casefold().replace("ё", "е")


def guessed_category(name: str) -> ServiceCategory:
    value = name.casefold().replace("ё", "е")
    haircut = "стрижк" in value and "стрижка бороды" not in value
    beard = "бород" in value or "усо" in value
    head = "голов" in value or "волос" in value
    camouflage = "камуфляж" in value
    if (
        "комплекс" in value
        or (haircut and beard)
        or (camouflage and ("+" in value or (head and beard)))
    ):
        return "combo"
    if camouflage:
        if head:
            return "head_camouflage"
        if beard:
            return "beard_camouflage"
    if haircut:
        return "haircut"
    if beard:
        return "beard"
    return "other"


def load_rules(session: Session, source_id: UUID) -> dict[str, str]:
    return dict(
        session.execute(
            select(DikidiCategoryRule.key, DikidiCategoryRule.category).where(
                DikidiCategoryRule.source_id == source_id
            )
        ).all()
    )


def category_for(name: str, external_id: str | None, rules: dict[str, str]) -> str:
    if external_id and (by_id := rules.get("id:" + external_id)) is not None:
        return by_id
    return rules.get(category_key(name), guessed_category(name))


def store_rule(
    session: Session,
    source_id: UUID,
    category: ServiceCategory,
    *,
    external_id: str | None = None,
    name: str | None = None,
) -> None:
    if (external_id is None) == (name is None) or category not in CATEGORIES:
        raise InvalidObservation("invalid_category_rule")
    key = (
        "id:" + identifier(external_id)
        if external_id is not None
        else category_key(name)
    )
    insert_rule = insert(DikidiCategoryRule).values(
        source_id=source_id, key=key, category=category
    )
    session.execute(
        insert_rule.on_conflict_do_update(
            index_elements=["source_id", "key"], set_={"category": category}
        )
    )


def catalog_categories(
    session: Session, source_id: UUID, organization_id: UUID
) -> dict[str, str]:
    from barberopt.integrations.models import ExternalIdentity, ServiceReference

    return dict(
        session.execute(
            select(ExternalIdentity.external_id, ServiceReference.category)
            .join(ServiceReference, ExternalIdentity.internal_id == ServiceReference.id)
            .where(
                ExternalIdentity.source_id == source_id,
                ExternalIdentity.kind == "service",
                ServiceReference.organization_id == organization_id,
            )
        ).all()
    )


def classify_service(
    name: str,
    external_id: str | None,
    rules: dict[str, str],
    catalog: dict[str, str],
) -> tuple[str | None, str]:
    if external_id and (configured := rules.get("id:" + external_id)) is not None:
        return configured, "configured_id"
    if external_id and (known := catalog.get(external_id)) in CATEGORIES - {"other"}:
        return known, "catalog_id"
    if (configured := rules.get(category_key(name))) is not None:
        return configured, "configured_label"
    estimate = guessed_category(name)
    if external_id is None and estimate != "other":
        return estimate, "recognized_label"
    return None, "unmapped"
