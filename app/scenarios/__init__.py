"""Scenario registry. Importing this package registers all five scenarios."""

from app.scenarios.registry import Scenario, registry

# Registration is a side effect of importing each module.
from app.scenarios import (  # noqa: F401
    appointment,
    availability,
    food_order,
    reservation,
    support_inquiry,
)
from app.scenarios.errors import ScenarioValidationError, UnknownScenarioError

__all__ = [
    "Scenario",
    "ScenarioValidationError",
    "UnknownScenarioError",
    "registry",
]
