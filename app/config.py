"""Environment configuration. Missing or invalid required values fail at startup."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.admin.passwords import password_hash_is_valid
from app.db import normalize_database_url
from app.enums import ScenarioType
from app.phone import require_e164

MachineDetectionMode = Literal["Enable", "DetectMessageEnd"]

_OPTIONAL_PHONE_FIELDS = (
    "test_target_phone_food_order",
    "test_target_phone_support_inquiry",
    "test_target_phone_appointment_booking",
    "test_target_phone_restaurant_reservation",
    "test_target_phone_item_availability",
)


class Settings(BaseSettings):
    """Process configuration loaded only from the environment (and an optional .env)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: Literal["local", "test", "production"] = "local"
    log_level: str = "INFO"
    # Off by default. When true, each voice turn logs the masked transcript,
    # extracted fields, merged slots, missing fields, and the question spoken.
    voice_debug: bool = False
    public_base_url: str
    database_url: str
    emergency_outbound_kill_switch: bool
    test_target_phone: str

    test_target_phone_food_order: str | None = None
    test_target_phone_support_inquiry: str | None = None
    test_target_phone_appointment_booking: str | None = None
    test_target_phone_restaurant_reservation: str | None = None
    test_target_phone_item_availability: str | None = None

    # Not required until later phases. Present so deploys can set them early.
    twilio_account_sid: str | None = None
    twilio_auth_token: SecretStr | None = None
    twilio_phone_number: str | None = None
    anthropic_api_key: SecretStr | None = None
    anthropic_model: str = "claude-haiku-4-5"
    # Tight caps so a voice turn cannot hang the call or run away on tokens.
    anthropic_max_tokens: int = Field(default=320, ge=64, le=800)
    anthropic_timeout_seconds: float = Field(default=8.0, ge=1.0, le=20.0)
    ws_token_ttl_seconds: int = Field(default=120, ge=30, le=300)
    inbound_silence_seconds: float = Field(default=15.0, ge=5.0, le=60.0)
    inbound_silence_prompts: int = Field(default=1, ge=0, le=2)
    # Extra wait after the agent stops speaking, before the silence window.
    # The countdown does not run during generation or playback.
    silence_grace_seconds: float = Field(default=3.0, ge=0.0, le=30.0)
    # How often the in-process worker looks for a due TARGET_OUTBOUND job.
    outbound_poll_seconds: float = Field(default=2.0, ge=0.2, le=120.0)
    # Twilio ring timeout. Busy, no-answer, failed, and canceled arrive as status callbacks.
    # 40 seconds leaves ringing time after international setup (for example +971).
    outbound_ring_timeout_seconds: int = Field(default=40, ge=5, le=600)
    # Delay before the single retry of an unanswered target call.
    outbound_no_answer_retry_seconds: int = Field(default=8, ge=0, le=300)
    # Customer callback ring timeout. Same default as the target call so international
    # setup still leaves time to answer before Twilio reports no-answer.
    callback_ring_timeout_seconds: int = Field(default=40, ge=5, le=600)
    outbound_worker_enabled: bool = True

    max_call_duration_seconds: int = Field(default=180, ge=30, le=900)
    daily_request_cap: int = Field(default=25, ge=1, le=10_000)
    max_concurrent_calls: int = Field(default=1, ge=1, le=10)
    callback_max_attempts: int = Field(default=2, ge=1, le=5)
    # Base delay after an unanswered callback. Attempt n waits base * 2^(n-1).
    callback_backoff_seconds: int = Field(default=60, ge=1, le=3600)
    # DetectMessageEnd waits for the voicemail beep before Twilio fetches TwiML.
    callback_machine_detection: MachineDetectionMode = "DetectMessageEnd"
    callback_pause_seconds: int = Field(default=1, ge=1, le=5)

    # Read-only /admin. Login is denied unless both secrets are set.
    # ADMIN_PASSWORD_HASH is a pbkdf2_sha256 hash, never the password itself.
    admin_password_hash: SecretStr | None = None
    admin_session_secret: SecretStr | None = None
    admin_session_ttl_seconds: int = Field(default=28_800, ge=60, le=604_800)
    admin_login_max_failures: int = Field(default=5, ge=1, le=50)
    admin_login_window_seconds: int = Field(default=900, ge=30, le=86_400)
    # 0 ignores X-Forwarded-For. Render's blueprint sets 1 for its edge proxy.
    trusted_proxy_hops: int = Field(default=0, ge=0, le=8)
    # 0 keeps every row. A positive value deletes terminal requests older than this.
    data_retention_days: int = Field(default=0, ge=0, le=3650)

    @field_validator(
        "test_target_phone_food_order",
        "test_target_phone_support_inquiry",
        "test_target_phone_appointment_booking",
        "test_target_phone_restaurant_reservation",
        "test_target_phone_item_availability",
        "twilio_account_sid",
        "twilio_phone_number",
        mode="before",
    )
    @classmethod
    def blank_to_none(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str) and value.strip() == "":
            return None
        return value

    @field_validator("log_level")
    @classmethod
    def known_log_level(cls, value: str) -> str:
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        normalized = value.strip().upper()
        if normalized not in allowed:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(allowed)}")
        return normalized

    @field_validator("public_base_url")
    @classmethod
    def origin_only(cls, value: str) -> str:
        parsed = urlparse(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("PUBLIC_BASE_URL must be an absolute http(s) origin")
        if parsed.username or parsed.password:
            raise ValueError("PUBLIC_BASE_URL must not include userinfo")
        if parsed.path not in {"", "/"} or parsed.query or parsed.params or parsed.fragment:
            raise ValueError("PUBLIC_BASE_URL must be an origin without a path, query, or fragment")
        return f"{parsed.scheme}://{parsed.netloc}"

    @field_validator("database_url")
    @classmethod
    def valid_database_url(cls, value: str) -> str:
        return normalize_database_url(value)

    @field_validator("emergency_outbound_kill_switch", mode="before")
    @classmethod
    def kill_switch_required(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and value.strip() == ""):
            raise ValueError("EMERGENCY_OUTBOUND_KILL_SWITCH is required")
        return value

    @field_validator("test_target_phone")
    @classmethod
    def default_target_phone(cls, value: str) -> str:
        return require_e164(value)

    @field_validator(*_OPTIONAL_PHONE_FIELDS)
    @classmethod
    def optional_target_phone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_e164(value)

    @field_validator("twilio_phone_number")
    @classmethod
    def optional_twilio_phone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_e164(value)

    @field_validator("anthropic_api_key", "twilio_auth_token", mode="before")
    @classmethod
    def blank_secret_to_none(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and value.strip() == ""):
            return None
        return value

    @field_validator("admin_password_hash", "admin_session_secret", mode="before")
    @classmethod
    def blank_admin_secret(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("admin_password_hash")
    @classmethod
    def admin_hash_format(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        if not password_hash_is_valid(value.get_secret_value()):
            raise ValueError(
                "ADMIN_PASSWORD_HASH must be a pbkdf2_sha256 hash with at least 100000 iterations"
            )
        return value

    @field_validator("admin_session_secret")
    @classmethod
    def admin_session_secret_length(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        length = len(value.get_secret_value())
        if length < 16 or length > 256:
            raise ValueError("ADMIN_SESSION_SECRET must be 16 to 256 characters")
        return value

    @model_validator(mode="after")
    def production_requires_https(self) -> Settings:
        if self.app_env == "production" and not self.public_base_url.startswith("https://"):
            raise ValueError("PUBLIC_BASE_URL must use https when APP_ENV=production")
        return self

    def phone_for_scenario(self, scenario: ScenarioType) -> str:
        field = f"test_target_phone_{scenario.value.lower()}"
        override = getattr(self, field)
        return override or self.test_target_phone


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
