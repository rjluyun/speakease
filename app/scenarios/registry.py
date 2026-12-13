"""Pluggable registry. Core orchestration looks scenarios up; it does not branch on them."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from pydantic import BaseModel

from app.enums import ScenarioType
from app.scenarios.errors import UnknownScenarioError


@dataclass(frozen=True)
class Scenario:
    scenario_type: ScenarioType
    description: str
    intake_prompt: str
    outbound_prompt: str
    summarize_outbound: Callable[..., str]
    summarize_callback: Callable[..., str]
    payload_model: type[BaseModel]
    outcome_model: type[BaseModel]
    validate_payload: Callable[..., BaseModel]
    validate_outcome: Callable[..., BaseModel]


class ScenarioRegistry:
    def __init__(self) -> None:
        self._scenarios: dict[ScenarioType, Scenario] = {}

    def register(self, scenario: Scenario) -> None:
        if scenario.scenario_type in self._scenarios:
            raise RuntimeError(f"{scenario.scenario_type.value} is already registered")
        self._scenarios[scenario.scenario_type] = scenario

    def get(self, scenario_type: ScenarioType | str) -> Scenario:
        key = self._coerce(scenario_type)
        try:
            return self._scenarios[key]
        except KeyError as exc:
            raise UnknownScenarioError(str(scenario_type)) from exc

    def all(self) -> tuple[Scenario, ...]:
        return tuple(self._scenarios[item] for item in ScenarioType if item in self._scenarios)

    def _coerce(self, scenario_type: ScenarioType | str) -> ScenarioType:
        if isinstance(scenario_type, ScenarioType):
            return scenario_type
        try:
            return ScenarioType(scenario_type)
        except ValueError as exc:
            raise UnknownScenarioError(str(scenario_type)) from exc


registry = ScenarioRegistry()
