"""API rate limiting tests (ASGP-11)."""

from pathlib import Path

from app.core.config import Settings
from app.core.ratelimit import RateLimiter, _is_rate_limited_action_path
from app.main import create_app

ADMIN = "admin-key-0123456789abcdef"
USER = "user-key-0123456789abcdef"
AGENT = "agent-key-0123456789abcdef"
AGENT_TWO = "agent-two-0123456789abcd"
KEYS = f"admin:ops:{ADMIN},user:alice:{USER},agent:agent-one:{AGENT},agent:agent-two:{AGENT_TWO}"


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_settings_default_disables_rate_limit_in_test_env(monkeypatch) -> None:
    monkeypatch.setenv("ASGP_ENVIRONMENT", "test")
    monkeypatch.delenv("ASGP_RATE_LIMIT_ENABLED", raising=False)
    assert Settings.from_environment().rate_limit_enabled is False

    monkeypatch.setenv("ASGP_ENVIRONMENT", "production")
    monkeypatch.setenv("ASGP_AUTH_MODE", "required")
    assert Settings.from_environment().rate_limit_enabled is True


def test_rate_limited_paths_cover_actions_drafts_consume_and_token_issuance() -> None:
    prefix = "/api/v1"
    for path in (
        "/api/v1/actions/verify",
        "/api/v1/intents/drafts",
        "/api/v1/approvals/abc/consume",
        "/api/v1/intents/sessions/abc/token",
    ):
        assert _is_rate_limited_action_path(path, prefix), path
    for path in (
        "/api/v1/health",
        "/api/v1/sessions",
        "/api/v1/intents/drafts/abc/confirm",
        "/api/v1/approvals/abc",
    ):
        assert not _is_rate_limited_action_path(path, prefix), path


def test_limiter_drops_idle_subjects() -> None:
    clock = FakeClock()
    limiter = RateLimiter(clock=clock)
    for index in range(10):
        limiter.consume("verify", f"ip:{index}", limit=5, window_seconds=60)
    assert limiter.tracked_subjects == 10

    clock.advance(61.0)
    for _ in range(1024):
        limiter.consume("verify", "ip:active", limit=5000, window_seconds=60)
    assert limiter.tracked_subjects == 1


def _test_client(app):
    """Avoid TestClient's background event-loop thread on sandboxed Windows hosts."""
    from starlette.testclient import TestClient as StarletteTestClient

    return StarletteTestClient(app)


def test_verify_endpoint_rate_limit_per_key_and_window_recovery(tmp_path: Path) -> None:
    clock = FakeClock()
    limiter = RateLimiter(clock=clock)
    app = create_app(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'rl.db').as_posix()}",
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        rate_limit_enabled=True,
        rate_limit_verify_requests=2,
        rate_limit_auth_requests=10,
        rate_limit_window_seconds=60,
        rate_limiter=limiter,
    )
    with _test_client(app) as client:
        client.post(
            "/api/v1/tools/register",
            json={"name": "read_file", "category": "read"},
            headers={"X-ASGP-Key": ADMIN},
        ).raise_for_status()
        session = client.post(
            "/api/v1/sessions",
            json={"intent": "Read notes", "allowed_tools": ["read_file"]},
            headers={"X-ASGP-Key": USER},
        ).json()
        sid = session["session_id"]
        payload = {"session_id": sid, "tool_name": "read_file", "parameters": {}}

        r1 = client.post("/api/v1/actions/verify", json=payload, headers={"X-ASGP-Key": AGENT})
        r2 = client.post("/api/v1/actions/verify", json=payload, headers={"X-ASGP-Key": AGENT})
        r3 = client.post("/api/v1/actions/verify", json=payload, headers={"X-ASGP-Key": AGENT})
        other_agent = client.post(
            "/api/v1/actions/verify", json=payload, headers={"X-ASGP-Key": AGENT_TWO}
        )

        assert r1.status_code == 200
        assert r1.headers["X-RateLimit-Limit"] == "2"
        assert r1.headers["X-RateLimit-Remaining"] == "1"
        assert r2.status_code == 200
        assert r2.headers["X-RateLimit-Remaining"] == "0"
        assert r3.status_code == 429
        assert int(r3.headers["Retry-After"]) >= 1
        assert other_agent.status_code == 200

        clock.advance(61.0)
        recovered = client.post(
            "/api/v1/actions/verify", json=payload, headers={"X-ASGP-Key": AGENT}
        )
        assert recovered.status_code == 200


def test_failed_auth_attempts_are_rate_limited(tmp_path: Path) -> None:
    clock = FakeClock()
    limiter = RateLimiter(clock=clock)
    app = create_app(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'rl_auth.db').as_posix()}",
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        rate_limit_enabled=True,
        rate_limit_verify_requests=50,
        rate_limit_auth_requests=2,
        rate_limit_window_seconds=60,
        rate_limiter=limiter,
    )
    with _test_client(app) as client:
        b1 = client.get("/api/v1/sessions", headers={"X-ASGP-Key": "wrong-key-0123456789"})
        b2 = client.get("/api/v1/sessions", headers={"X-ASGP-Key": "wrong-key-0123456789"})
        b3 = client.get("/api/v1/sessions", headers={"X-ASGP-Key": "wrong-key-0123456789"})
        health = client.get("/api/v1/health")

        assert b1.status_code == 401
        assert b2.status_code == 401
        assert b3.status_code == 429
        assert "Retry-After" in b3.headers
        assert health.status_code == 200
