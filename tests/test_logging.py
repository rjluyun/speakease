"""Structured logs mask phone numbers before they are formatted."""

import json
import logging

from app.log_setup import JsonFormatter, PhoneMaskFilter, configure_logging
from app.phone import mask_phone, mask_text, require_e164


def test_mask_phone_keeps_last_four() -> None:
    assert mask_phone("+15555550100") == "+155****0100"
    assert "+15555550100" not in mask_text("dialing +15555550100 now")
    assert "0100" in mask_text("dialing +15555550100 now")


def test_formatted_numbers_are_masked() -> None:
    masked = mask_text("callback (555) 555-0100 today")
    assert "(555) 555-0100" not in masked
    assert "0100" in masked


def test_json_formatter_masks_arguments() -> None:
    record = logging.LogRecord(
        name="speakease.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="dialing %s for %s",
        args=("+15555550199", {"phone": "+15555550100"}),
        exc_info=None,
    )
    assert PhoneMaskFilter().filter(record) is True
    payload = json.loads(JsonFormatter().format(record))
    assert payload["level"] == "INFO"
    assert payload["logger"] == "speakease.test"
    assert "+15555550199" not in payload["message"]
    assert "+15555550100" not in payload["message"]
    assert "0199" in payload["message"]
    assert "0100" in payload["message"]


def test_log_filter_redacts_api_keys() -> None:
    record = logging.LogRecord(
        name="speakease.test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="provider failed key=%s",
        args=("sk-ant-api03-secretvalue",),
        exc_info=None,
    )
    assert PhoneMaskFilter().filter(record) is True
    message = record.getMessage()
    assert "sk-ant-api03-secretvalue" not in message
    assert "[redacted]" in message


def test_configure_logging_is_idempotent() -> None:
    configure_logging("INFO")
    logger = logging.getLogger("speakease")
    json_handlers = [handler for handler in logger.handlers if isinstance(handler.formatter, JsonFormatter)]
    configure_logging("DEBUG")
    json_handlers_after = [handler for handler in logger.handlers if isinstance(handler.formatter, JsonFormatter)]
    assert len(json_handlers) == 1
    assert json_handlers_after == json_handlers
    assert logger.level == logging.DEBUG


def test_require_e164_rejects_non_e164() -> None:
    assert require_e164("+15555550100") == "+15555550100"
    for value in ("5555550100", "+1555", "++15555550100"):
        try:
            require_e164(value)
        except ValueError:
            continue
        raise AssertionError(f"{value} should have been rejected")
