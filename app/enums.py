"""Canonical enums for the request lifecycle, calls, and jobs.

``request_status`` is the only request lifecycle. Outcome and callback status
are separate so a completed call can be CONFIRMED, UNSUCCESSFUL, or UNCERTAIN
without overloading the state machine.
"""

from __future__ import annotations

import enum


class ScenarioType(str, enum.Enum):
    FOOD_ORDER = "FOOD_ORDER"
    SUPPORT_INQUIRY = "SUPPORT_INQUIRY"
    APPOINTMENT_BOOKING = "APPOINTMENT_BOOKING"
    RESTAURANT_RESERVATION = "RESTAURANT_RESERVATION"
    ITEM_AVAILABILITY = "ITEM_AVAILABILITY"


class RequestStatus(str, enum.Enum):
    IN_PROGRESS = "IN_PROGRESS"
    INCOMPLETE = "INCOMPLETE"
    AUTHORIZED = "AUTHORIZED"
    CALLING_TARGET = "CALLING_TARGET"
    COMPLETED = "COMPLETED"


class Outcome(str, enum.Enum):
    CONFIRMED = "CONFIRMED"
    UNSUCCESSFUL = "UNSUCCESSFUL"
    UNCERTAIN = "UNCERTAIN"


class CallbackStatus(str, enum.Enum):
    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    SENT = "SENT"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class CallType(str, enum.Enum):
    CUSTOMER_INBOUND = "CUSTOMER_INBOUND"
    TARGET_OUTBOUND = "TARGET_OUTBOUND"
    CUSTOMER_CALLBACK = "CUSTOMER_CALLBACK"


class JobType(str, enum.Enum):
    TARGET_OUTBOUND = "TARGET_OUTBOUND"
    CUSTOMER_CALLBACK = "CUSTOMER_CALLBACK"


class JobStatus(str, enum.Enum):
    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
