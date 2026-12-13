"""Errors raised when a scenario payload or outcome violates its bounds."""

from __future__ import annotations

from app.enums import ScenarioType


class UnknownScenarioError(ValueError):
    def __init__(self, scenario_type: str) -> None:
        self.scenario_type = scenario_type
        super().__init__(f"Unknown scenario: {scenario_type}")


class ScenarioValidationError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str,
        scenario_type: ScenarioType | None = None,
    ) -> None:
        self.code = code
        self.scenario_type = scenario_type
        super().__init__(message)


class BudgetExceededError(ScenarioValidationError):
    def __init__(self, total: object, budget: object) -> None:
        self.total = total
        self.budget = budget
        super().__init__(
            "Estimated or confirmed total exceeds the authorized budget",
            code="BUDGET_EXCEEDED",
            scenario_type=ScenarioType.FOOD_ORDER,
        )
