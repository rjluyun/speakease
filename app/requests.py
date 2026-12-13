"""Create a request row after schema and allowlist checks."""

from __future__ import annotations

import logging
import uuid
from decimal import Decimal

from sqlalchemy.orm import Session

from app.enums import CallbackStatus, RequestStatus, ScenarioType
from app.jsonutil import to_jsonable
from app.models import ServiceRequest, Target
from app.phone import require_e164
from app.scenarios import registry
from app.targets import AllowlistError, assert_allowlisted

logger = logging.getLogger("speakease.requests")


def create_service_request(
    session: Session,
    *,
    customer_phone: str,
    scenario_type: ScenarioType | str,
    target_id: uuid.UUID | None = None,
    request_payload: dict | None = None,
    authorized_budget: Decimal | None = None,
) -> ServiceRequest:
    """Insert an IN_PROGRESS request.

    A payload, when present, is validated by the scenario registry before it
    is stored. The target, when present, must be an active test target for
    that scenario.
    """
    scenario = registry.get(scenario_type)
    phone = require_e164(customer_phone)
    stored_payload = None
    if request_payload is not None:
        parsed = scenario.validate_payload(request_payload, authorized_budget=authorized_budget)
        stored_payload = to_jsonable(parsed.model_dump(mode="json"))
    if target_id is not None:
        target = session.get(Target, target_id)
        if target is None:
            raise AllowlistError("Target not found")
        assert_allowlisted(target, scenario.scenario_type)

    row = ServiceRequest(
        customer_phone=phone,
        target_id=target_id,
        scenario_type=scenario.scenario_type,
        request_payload=stored_payload,
        authorized_budget=authorized_budget,
        request_status=RequestStatus.IN_PROGRESS,
        callback_status=CallbackStatus.PENDING,
    )
    session.add(row)
    session.flush()
    logger.info(
        "request created request_id=%s scenario=%s",
        row.request_id,
        row.scenario_type.value,
    )
    return row
