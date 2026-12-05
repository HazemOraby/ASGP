import pytest
from app.core.config import Settings, get_settings
from pydantic import ValidationError


def test_api_prefix_is_normalized() -> None:
    assert Settings(api_prefix="/api/v1/").api_prefix == "/api/v1"


def test_invalid_api_prefix_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(api_prefix="api/v1")


def test_preapproval_ttl_has_safe_configurable_bounds(monkeypatch) -> None:
    monkeypatch.setenv("ASGP_PREAPPROVAL_TTL_SECONDS", "7200")
    assert Settings.from_environment().preapproval_ttl_seconds == 7200
    with pytest.raises(ValidationError):
        Settings(preapproval_ttl_seconds=0)


def test_http_hardening_settings_and_asgp_env_fallback(monkeypatch) -> None:
    get_settings.cache_clear()
    try:
        monkeypatch.delenv("ASGP_ENVIRONMENT", raising=False)
        monkeypatch.setenv("ASGP_ENV", "production")
        monkeypatch.setenv("ASGP_AUTH_MODE", "required")
        monkeypatch.setenv("ASGP_REQUIRE_INTENT_TOKEN", "true")
        monkeypatch.setenv("ASGP_MAX_REQUEST_BODY_BYTES", "2048")
        monkeypatch.setenv("ASGP_REQUEST_TIMEOUT_SECONDS", "12.5")

        loaded = Settings.from_environment()
        assert loaded.environment == "production"
        assert loaded.max_request_body_bytes == 2048
        assert loaded.request_timeout_seconds == 12.5
    finally:
        get_settings.cache_clear()

    with pytest.raises(ValidationError):
        Settings(max_request_body_bytes=512)
    with pytest.raises(ValidationError):
        Settings(request_timeout_seconds=0)
