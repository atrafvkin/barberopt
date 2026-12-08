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
    if "комплекс" in value or (haircut and beard):
        return "combo"
    if "камуфляж" in value:
        if "голов" in value or "волос" in value:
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
