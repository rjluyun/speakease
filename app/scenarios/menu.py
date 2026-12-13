"""Fixed fictional pizza menu. Prices are estimates, not a live quote."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum


class PizzaSize(str, Enum):
    SMALL = "SMALL"
    MEDIUM = "MEDIUM"
    LARGE = "LARGE"


@dataclass(frozen=True)
class Pizza:
    item_id: str
    name: str
    prices: dict[PizzaSize, Decimal]


def _prices(small: str, medium: str, large: str) -> dict[PizzaSize, Decimal]:
    return {
        PizzaSize.SMALL: Decimal(small),
        PizzaSize.MEDIUM: Decimal(medium),
        PizzaSize.LARGE: Decimal(large),
    }


# Three fictional pizzas. Estimated prices are bounds for authorized_budget.
MENU: tuple[Pizza, ...] = (
    Pizza("margherita", "Margherita", _prices("9.50", "13.00", "16.50")),
    Pizza("pepperoni", "Pepperoni", _prices("11.00", "15.00", "18.50")),
    Pizza("veggie", "Veggie Supreme", _prices("11.50", "15.50", "19.00")),
)

MENU_BY_ID: dict[str, Pizza] = {pizza.item_id: pizza for pizza in MENU}


def quote_total(menu_item_id: str, size: PizzaSize, quantity: int) -> Decimal:
    pizza = MENU_BY_ID[menu_item_id]
    return (pizza.prices[size] * quantity).quantize(Decimal("0.01"))
