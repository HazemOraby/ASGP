"""ASGP-62: ASGP_ENVIRONMENT=production refuses insecure defaults at start-up."""

import base64
import logging

import pytest
from app.core.config import get_settings
from app.main import create_app
from fastapi.testclient import TestClient

STRONG = "k" * 40
GOOD_KEYS = f"admin:ops:{STRONG}a,user:reviewer:{STRONG}u,agent:bot:{STRONG}g"
GOOD_DB = "postgresql+psycopg://asgp:a-long-random-database-password@db:5432/asgp"
SIGNING_KEY = base64.b64encode(bytes(range(32))).decode("ascii")


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch):
    """A production configuration with nothing insecure; each test breaks one thing."""

    def configure(**overrides: str) -> None:
        values = {
            "ASGP_ENVIRONMENT": "production",
            "ASGP_AUTH_MODE": "required",
            "ASGP_API_KEYS": GOOD_KEYS,
            "ASGP_INTENT_SIGNING_KEY": SIGNING_KEY,
            "ASGP_DATABASE_URL": GOOD_DB,
            "ASGP_ALLOWED_ORIGINS": "https://asgp.example.org,http://localhost:4173",
            "ASGP_RATE_LIMIT_ENABLED": "false",
        }
        monkeypatch.delenv("ASGP_WORKERS", raising=False)
        monkeypatch.delenv("ASGP_RATE_LIMIT_BACKEND", raising=False)
        values.update(overrides)
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv("ASGP_EXPOSE_DOCS", raising=False)
        monkeypatch.delenv("ASGP_REQUIRE_INTENT_TOKEN", raising=False)
        get_settings.cache_clear()

    yield configure
    get_settings.cache_clear()


def test_a_secure_production_configuration_starts(production) -> None:
    production()
    assert create_app() is not None


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        (
            {"ASGP_API_KEYS": GOOD_KEYS + ",user:demo:dev-user-key-change-me"},
            "entry 4 has a placeholder key",
        ),
        (
            {"ASGP_API_KEYS": GOOD_KEYS + ",user:demo:replace-with-a-long-random-user-key"},
            "entry 4 has a placeholder key",
        ),
        (
            {"ASGP_API_KEYS": GOOD_KEYS + ",user:short:only-twenty-chars-xx"},
            "entry 4 has a key shorter than 32 characters",
        ),
        ({"ASGP_API_KEYS": ""}, "ASGP_API_KEYS is empty"),
        ({"ASGP_INTENT_SIGNING_KEY": ""}, "ASGP_INTENT_SIGNING_KEY is not set"),
        ({"ASGP_DATABASE_URL": "sqlite+pysqlite:///./asgp.db"}, "points at SQLite"),
        (
            {"ASGP_DATABASE_URL": "postgresql+psycopg://asgp:change-me@postgres:5432/asgp"},
            "default database password",
        ),
        ({"ASGP_ALLOWED_ORIGINS": "*"}, "wildcard origin '*'"),
        ({"ASGP_ALLOWED_ORIGINS": "https://*.example.org"}, "wildcard origin"),
        (
            {"ASGP_ALLOWED_ORIGINS": "http://asgp.example.org"},
            "'http://asgp.example.org' must be https",
        ),
        (
            {
                "ASGP_RATE_LIMIT_ENABLED": "true",
                "ASGP_RATE_LIMIT_BACKEND": "memory",
            },
            "ASGP_RATE_LIMIT_BACKEND=memory does not share rate limits across multiple workers",
        ),
    ],
)
def test_production_refuses_each_insecure_default(production, overrides, message) -> None:
    production(**overrides)
    with pytest.raises(RuntimeError, match="refuses to start") as error:
        create_app()
    assert message in str(error.value)


def test_the_refusal_lists_every_problem_at_once(production) -> None:
    production(
        ASGP_API_KEYS="admin:ops:dev-admin-key-change-me",
        ASGP_INTENT_SIGNING_KEY="",
        ASGP_DATABASE_URL="sqlite+pysqlite:///./asgp.db",
        ASGP_ALLOWED_ORIGINS="*",
    )
    with pytest.raises(RuntimeError) as error:
        create_app()
    text = str(error.value)
    for message in ("placeholder", "ASGP_INTENT_SIGNING_KEY", "SQLite", "wildcard"):
        assert message in text


def test_plain_http_localhost_origins_are_allowed(production) -> None:
    production(ASGP_ALLOWED_ORIGINS="http://localhost:4173,http://127.0.0.1:4173,http://[::1]:80")
    assert create_app() is not None


def test_docs_are_off_in_production(production) -> None:
    production()
    client = TestClient(create_app())
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404, path


def test_docs_can_be_exposed_in_production_on_purpose(production, monkeypatch) -> None:
    production()
    monkeypatch.setenv("ASGP_EXPOSE_DOCS", "true")
    get_settings.cache_clear()
    client = TestClient(create_app())
    assert client.get("/openapi.json").status_code == 200
    assert client.get("/docs").status_code == 200


def test_development_only_warns(production, caplog: pytest.LogCaptureFixture) -> None:
    production(
        ASGP_ENVIRONMENT="development",
        ASGP_API_KEYS="admin:ops:dev-admin-key-change-me",
        ASGP_INTENT_SIGNING_KEY="",
        ASGP_DATABASE_URL="sqlite+pysqlite:///:memory:",
        ASGP_ALLOWED_ORIGINS="*",
    )
    with caplog.at_level(logging.WARNING, logger="app.main"):
        app = create_app()
    warnings = " ".join(record.getMessage() for record in caplog.records)
    for message in ("placeholder", "ASGP_INTENT_SIGNING_KEY", "SQLite", "wildcard"):
        assert message in warnings
    assert TestClient(app).get("/openapi.json").status_code == 200  # docs stay on
