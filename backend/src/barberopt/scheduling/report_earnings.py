"""Calculate operational gross amounts and earnings without treating them as payment."""

from collections import Counter
from collections.abc import Sequence

from barberopt.scheduling.report_rules import calculate_percentage
from barberopt.scheduling.report_schemas import (
    ReportCamouflage,
    ReportRuleView,
    ReportSale,
    ReportService,
    ReportTotals,
    ServiceCategory,
)


def _exact(amounts: Sequence[int | None], complete: bool) -> int | None:
    if not complete or any(amount is None for amount in amounts):
        return None
    return sum(amount for amount in amounts if amount is not None)


def calculate_earnings(
    services: list[ReportService],
    camouflages: list[ReportCamouflage],
    sales: list[ReportSale],
    *,
    rule: ReportRuleView,
    tips: int | None,
    services_complete: bool,
    sales_complete: bool,
) -> ReportTotals:
    service_amounts = [service.gross_kopecks for service in services]
    camouflage_amounts = [
        item.report_reward.service_price_kopecks for item in camouflages
    ]
    sale_amounts = [sale.gross_kopecks for sale in sales]
    ordinary_rewards = [
        calculate_percentage(service.gross_kopecks, rule.haircut_rate_bps)
        if service.category == "haircut" and service.gross_kopecks is not None
        else None
        for service in services
    ]
    camouflage_rewards = [item.report_reward.reward_kopecks for item in camouflages]
    sale_rewards = [
        calculate_percentage(amount, rule.sale_rate_bps) if amount is not None else None
        for amount in sale_amounts
    ]
    service_gross = _exact([*service_amounts, *camouflage_amounts], services_complete)
    sale_gross = _exact(sale_amounts, sales_complete)
    ordinary = _exact(ordinary_rewards, services_complete)
    camouflage = _exact(camouflage_rewards, services_complete)
    sale_reward = _exact(sale_rewards, sales_complete)
    worker_share = _exact([ordinary, camouflage, sale_reward], True)
    earnings = _exact([worker_share, tips], True)
    known = [
        amount
        for amount in [*ordinary_rewards, *camouflage_rewards, *sale_rewards, tips]
        if amount is not None
    ]
    client_ids = {service.client_id for service in services}
    client_ids.update(item.client_id for item in camouflages)
    quantities: Counter[ServiceCategory] = Counter()
    for service in services:
        quantities[service.category] += service.quantity
    if camouflages:
        quantities["camouflage"] = len(camouflages)
    return ReportTotals(
        clients=len(client_ids)
        if services_complete and None not in client_ids
        else None,
        service_quantity_by_category=dict(sorted(quantities.items())),
        services_kopecks=service_gross,
        sales_kopecks=sale_gross,
        ordinary_reward_kopecks=ordinary,
        camouflage_reward_kopecks=camouflage,
        sales_reward_kopecks=sale_reward,
        tips_kopecks=tips,
        earnings_kopecks=earnings,
        known_earnings_kopecks=sum(known) if known else earnings,
        barbershop_share_before_expenses_kopecks=(
            service_gross + sale_gross - worker_share
            if service_gross is not None
            and sale_gross is not None
            and worker_share is not None
            else None
        ),
    )
