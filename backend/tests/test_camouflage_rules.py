from datetime import UTC, datetime

import pytest

from barberopt.inventory.camouflage_procedure_models import InventoryCamouflageRule
from barberopt.inventory.camouflage_rules import apply_rule, calculate_reward


@pytest.mark.parametrize(
    ("system", "procedure_kind", "price", "expected_ml", "status", "amount"),
    [
        ("kondor", "beard", 100_000, 15, "calculated", 31_500),
        ("kondor", "head", 150_000, 70, "calculated", 54_000),
        ("american_crew", "beard", 150_000, 15, "calculated", 45_000),
        ("american_crew", "head", 200_000, 70, "calculated", 67_500),
        ("kondor", "beard", 30_010, 15, "calculated", 5),
        ("kondor", "beard", 30_001, 15, "calculated", 0),
        ("kondor", "beard", 30_000, 15, "calculated", 0),
        ("kondor", "head", None, 70, "unknown_price", None),
        ("american_crew", "head", 49_999, 70, "owner_decision", None),
    ],
)
def test_exact_reward_and_norm(
    system, procedure_kind, price, expected_ml, status, amount
):
    base = InventoryCamouflageRule(
        system=system,
        version=1,
        effective_at=datetime(2030, 1, 1, tzinfo=UTC),
        head_dye_ml=70,
        head_developer_ml=70,
        beard_dye_ml=15,
        beard_developer_ml=15,
        fixed_deduction_kopecks=30_000 if system == "kondor" else 50_000,
        reward_rate_bps=4_500,
    )
    rule = apply_rule(base, procedure_kind)
    reward = calculate_reward(price, rule)
    assert (rule.dye_ml, rule.developer_ml) == (expected_ml, expected_ml)
    assert reward.service_price_kopecks == price
    assert (reward.status, reward.reward_kopecks) == (status, amount)
