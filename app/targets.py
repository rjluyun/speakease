"""Allowlist rules for outbound test targets."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.enums import ScenarioType
from app.models import Target


class AllowlistError(Exception):
    """The target is missing, inactive, not a test target, or the wrong scenario."""


def assert_allowlisted(target: Target, scenario_type: ScenarioType) -> None:
    if target.target_type != scenario_type:
        raise AllowlistError("Target scenario does not match the request")
    if not target.is_test_target:
        raise AllowlistError("Outbound calls require an allowlisted test target")
    if not target.is_active:
        raise AllowlistError("Target is not active")


def get_active_test_targets(session: Session, scenario_type: ScenarioType) -> list[Target]:
    rows = session.scalars(
        select(Target)
        .where(Target.target_type == scenario_type)
        .where(Target.is_test_target.is_(True))
        .where(Target.is_active.is_(True))
        .order_by(Target.target_name.asc(), Target.target_id.asc())
    )
    return list(rows)
