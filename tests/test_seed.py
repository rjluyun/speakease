"""Env-based allowlist seeding and target checks."""

import pytest
from sqlalchemy import select

from app.config import Settings
from app.enums import ScenarioType
from app.models import Target
from app.seed import TARGET_NAMES, seed_test_targets
from app.targets import AllowlistError, assert_allowlisted, get_active_test_targets


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "public_base_url": "https://speakease.example.com",
        "database_url": "sqlite://",
        "emergency_outbound_kill_switch": True,
        "test_target_phone": "+15555550100",
        "app_env": "test",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_seed_creates_one_active_test_target_per_scenario(session) -> None:
    seeded = seed_test_targets(session, _settings())
    assert {row.target_type for row in seeded} == set(ScenarioType)
    for scenario in ScenarioType:
        active = get_active_test_targets(session, scenario)
        assert len(active) == 1
        assert active[0].phone_number == "+15555550100"
        assert active[0].is_test_target is True
        assert active[0].is_active is True
        assert active[0].target_name == TARGET_NAMES[scenario]


def test_seed_is_idempotent_and_retires_the_previous_phone(session) -> None:
    seed_test_targets(session, _settings())
    seed_test_targets(
        session,
        _settings(test_target_phone_food_order="+15555550199"),
    )
    active = get_active_test_targets(session, ScenarioType.FOOD_ORDER)
    assert len(active) == 1
    assert active[0].phone_number == "+15555550199"
    retired = session.scalars(
        select(Target).where(
            Target.target_type == ScenarioType.FOOD_ORDER,
            Target.phone_number == "+15555550100",
        )
    ).one()
    assert retired.is_active is False
    again = seed_test_targets(session, _settings(test_target_phone_food_order="+15555550199"))
    assert len(again) == len(ScenarioType)
    assert len(get_active_test_targets(session, ScenarioType.FOOD_ORDER)) == 1


def test_allowlist_rejects_inactive_non_test_and_mismatched_targets(target) -> None:
    assert_allowlisted(target, ScenarioType.FOOD_ORDER)
    target.is_active = False
    with pytest.raises(AllowlistError):
        assert_allowlisted(target, ScenarioType.FOOD_ORDER)
    target.is_active = True
    target.is_test_target = False
    with pytest.raises(AllowlistError):
        assert_allowlisted(target, ScenarioType.FOOD_ORDER)
    target.is_test_target = True
    with pytest.raises(AllowlistError):
        assert_allowlisted(target, ScenarioType.SUPPORT_INQUIRY)
