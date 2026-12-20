"""Fail-fast settings validation."""

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.enums import ScenarioType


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


def test_valid_settings_normalize_origin_and_database_url() -> None:
    settings = _settings(
        public_base_url="https://speakease.example.com/",
        database_url="postgres://speakease:speakease@localhost:5432/speakease",
        emergency_outbound_kill_switch="false",
        log_level="debug",
    )
    assert settings.public_base_url == "https://speakease.example.com"
    assert settings.database_url == "postgresql+psycopg://speakease:speakease@localhost:5432/speakease"
    assert settings.emergency_outbound_kill_switch is False
    assert settings.log_level == "DEBUG"


def test_postgresql_scheme_is_normalized() -> None:
    settings = _settings(database_url="postgresql://speakease@localhost/speakease")
    assert settings.database_url.startswith("postgresql+psycopg://")


@pytest.mark.parametrize(
    "missing",
    ["public_base_url", "database_url", "emergency_outbound_kill_switch", "test_target_phone"],
)
def test_missing_required_value_fails(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    for key in (
        "PUBLIC_BASE_URL",
        "DATABASE_URL",
        "EMERGENCY_OUTBOUND_KILL_SWITCH",
        "TEST_TARGET_PHONE",
    ):
        monkeypatch.delenv(key, raising=False)
    values = {
        "public_base_url": "https://speakease.example.com",
        "database_url": "sqlite://",
        "emergency_outbound_kill_switch": True,
        "test_target_phone": "+15555550100",
    }
    values.pop(missing)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)


@pytest.mark.parametrize(
    "url",
    [
        "not-a-url",
        "ftp://speakease.example.com",
        "https://speakease.example.com/voice",
        "https://user:pass@speakease.example.com",
        "https://speakease.example.com?x=1",
    ],
)
def test_public_base_url_must_be_an_origin(url: str) -> None:
    with pytest.raises(ValidationError):
        _settings(public_base_url=url)


def test_local_http_origin_is_allowed() -> None:
    settings = _settings(app_env="local", public_base_url="http://localhost:8000")
    assert settings.public_base_url == "http://localhost:8000"


def test_production_requires_https() -> None:
    with pytest.raises(ValidationError):
        _settings(app_env="production", public_base_url="http://speakease.example.com")
    settings = _settings(app_env="production", public_base_url="https://speakease.example.com")
    assert settings.public_base_url.startswith("https://")


@pytest.mark.parametrize("phone", ["15555550100", "+012345678", "555-0100", "+1555", "not-a-phone"])
def test_test_target_phone_must_be_e164(phone: str) -> None:
    with pytest.raises(ValidationError):
        _settings(test_target_phone=phone)


def test_blank_kill_switch_fails() -> None:
    with pytest.raises(ValidationError):
        _settings(emergency_outbound_kill_switch="")


def test_invalid_kill_switch_fails() -> None:
    with pytest.raises(ValidationError):
        _settings(emergency_outbound_kill_switch="maybe")


def test_per_scenario_phone_override_and_blank() -> None:
    settings = _settings(
        test_target_phone_food_order="+15555550199",
        test_target_phone_support_inquiry="",
    )
    assert settings.phone_for_scenario(ScenarioType.FOOD_ORDER) == "+15555550199"
    assert settings.phone_for_scenario(ScenarioType.SUPPORT_INQUIRY) == "+15555550100"
    assert settings.test_target_phone_support_inquiry is None


def test_invalid_scenario_override_fails() -> None:
    with pytest.raises(ValidationError):
        _settings(test_target_phone_appointment_booking="5550100")


@pytest.mark.parametrize("database_url", ["", "mysql://localhost/speakease", "not-a-database"])
def test_database_url_must_be_postgres_or_sqlite(database_url: str) -> None:
    with pytest.raises(ValidationError):
        _settings(database_url=database_url)


def test_cost_caps_are_bounded() -> None:
    with pytest.raises(ValidationError):
        _settings(max_call_duration_seconds=10)
    settings = _settings(daily_request_cap=25, max_concurrent_calls=1)
    assert settings.daily_request_cap == 25
    assert settings.max_concurrent_calls == 1
    assert settings.silence_grace_seconds == 3.0
    assert settings.inbound_silence_seconds == 15.0
    assert settings.outbound_ring_timeout_seconds == 40
    assert settings.outbound_no_answer_retry_seconds == 8
    assert settings.callback_ring_timeout_seconds == 40
    assert settings.trusted_proxy_hops == 0
    assert settings.data_retention_days == 0
    with pytest.raises(ValidationError):
        _settings(trusted_proxy_hops=-1)
    with pytest.raises(ValidationError):
        _settings(data_retention_days=-1)
    with pytest.raises(ValidationError):
        _settings(silence_grace_seconds=-0.1)


def test_blank_secret_is_absent() -> None:
    settings = _settings(twilio_auth_token="", anthropic_api_key="", twilio_phone_number="")
    assert settings.twilio_auth_token is None
    assert settings.anthropic_api_key is None
    assert settings.twilio_phone_number is None


def test_invalid_log_level_fails() -> None:
    with pytest.raises(ValidationError):
        _settings(log_level="verbose")


def test_admin_secrets_are_optional_and_blank_is_unconfigured() -> None:
    settings = _settings()
    assert settings.admin_password_hash is None
    assert settings.admin_session_secret is None
    assert settings.admin_session_ttl_seconds == 28800
    assert settings.admin_login_max_failures == 5
    assert settings.admin_login_window_seconds == 900
    blank = _settings(admin_password_hash="  ", admin_session_secret="")
    assert blank.admin_password_hash is None
    assert blank.admin_session_secret is None


def test_admin_password_hash_must_be_pbkdf2() -> None:
    from app.admin.passwords import hash_password

    with pytest.raises(ValidationError):
        _settings(admin_password_hash="plaintext-password")
    stored = hash_password("correct-horse", iterations=100_000)
    settings = _settings(admin_password_hash=stored, admin_session_secret="x" * 16)
    assert settings.admin_password_hash is not None
    assert settings.admin_password_hash.get_secret_value() == stored


def test_admin_session_secret_must_be_long_enough() -> None:
    with pytest.raises(ValidationError):
        _settings(admin_session_secret="short-secret")
    with pytest.raises(ValidationError):
        _settings(admin_session_ttl_seconds=10)
