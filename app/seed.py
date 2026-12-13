"""Seed one active fictional test target per scenario from the environment.

Run with ``python -m app.seed`` after migrations. Re-running is safe: the phone
in the environment stays active, and other targets for that scenario are
deactivated so the allowlist matches configuration.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_engine, get_session_factory
from app.enums import ScenarioType
from app.log_setup import configure_logging
from app.models import Target

logger = logging.getLogger("speakease.seed")

TARGET_NAMES: dict[ScenarioType, str] = {
    ScenarioType.FOOD_ORDER: "Fictional Pizza Counter",
    ScenarioType.SUPPORT_INQUIRY: "Fictional Support Desk",
    ScenarioType.APPOINTMENT_BOOKING: "Fictional Clinic Desk",
    ScenarioType.RESTAURANT_RESERVATION: "Fictional Bistro Desk",
    ScenarioType.ITEM_AVAILABILITY: "Fictional Corner Store",
}


def seed_test_targets(session: Session, settings: Settings) -> list[Target]:
    """Upsert the env allowlist and return the active target for each scenario."""
    seeded: list[Target] = []
    for scenario in ScenarioType:
        phone = settings.phone_for_scenario(scenario)
        name = TARGET_NAMES[scenario]
        rows = list(session.scalars(select(Target).where(Target.target_type == scenario)).all())
        match: Target | None = None
        for target in rows:
            if target.phone_number == phone:
                match = target
                target.target_name = name
                target.is_test_target = True
                target.is_active = True
            elif target.is_active:
                target.is_active = False
        if match is None:
            match = Target(
                target_name=name,
                target_type=scenario,
                phone_number=phone,
                is_test_target=True,
                is_active=True,
            )
            session.add(match)
        seeded.append(match)
    session.flush()
    return seeded


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = get_engine(settings.database_url)
    factory = get_session_factory(engine)
    with factory() as session:
        targets = seed_test_targets(session, settings)
        session.commit()
        for target in targets:
            logger.info(
                "test target ready scenario=%s target_id=%s phone=%s",
                target.target_type.value,
                target.target_id,
                target.phone_number,
            )


if __name__ == "__main__":
    main()
