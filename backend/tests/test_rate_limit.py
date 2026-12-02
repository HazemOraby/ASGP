"""API rate limiting tests (ASGP-11)."""

from pathlib import Path

from app.core.config import Settings
from app.core.ratelimit import RateLimiter, RateLimitMiddleware, _is_rate_limited_action_path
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


def test_valid_keys_pass_during_auth_failure_lockout(tmp_path: Path) -> None:
    """One client guessing keys must not lock out legitimate callers behind the same IP."""
    clock = FakeClock()
    app = create_app(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'rl_lockout.db').as_posix()}",
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        rate_limit_enabled=True,
        rate_limit_verify_requests=50,
        rate_limit_auth_requests=2,
        rate_limit_window_seconds=60,
        rate_limiter=RateLimiter(clock=clock),
    )
    wrong = {"X-ASGP-Key": "wrong-key-0123456789"}
    with _test_client(app) as client:
        assert client.get("/api/v1/sessions", headers=wrong).status_code == 401
        assert client.get("/api/v1/sessions", headers=wrong).status_code == 401

        # The IP is now locked out for anyone without a valid key...
        locked_wrong = client.get("/api/v1/sessions", headers=wrong)
        locked_missing = client.get("/api/v1/sessions")
        bearer_wrong = client.get(
            "/api/v1/sessions", headers={"Authorization": "Bearer wrong-key-0123456789"}
        )
        # ...but valid keys still work, via either header form.
        valid_user = client.get("/api/v1/sessions", headers={"X-ASGP-Key": USER})
        valid_bearer = client.get("/api/v1/sessions", headers={"Authorization": f"Bearer {USER}"})

        assert locked_wrong.status_code == 429
        assert int(locked_wrong.headers["Retry-After"]) >= 1
        assert locked_missing.status_code == 429
        assert "Retry-After" in locked_missing.headers
        assert bearer_wrong.status_code == 429
        assert valid_user.status_code == 200
        assert valid_bearer.status_code == 200

        clock.advance(61.0)
        assert client.get("/api/v1/sessions", headers=wrong).status_code == 401


def test_authenticator_errors_never_lift_the_lockout() -> None:
    import anyio

    calls: list[str] = []

    async def downstream(scope, receive, send) -> None:
        calls.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    def broken_authenticator(key: str) -> bool:
        raise RuntimeError("auth backend down")

    limiter = RateLimiter(clock=FakeClock())
    for _ in range(2):
        limiter.record("auth_fail", "10.0.0.7", window_seconds=60)
    middleware = RateLimitMiddleware(
        downstream,
        limiter=limiter,
        api_prefix="/api/v1",
        verify_limit=50,
        auth_limit=2,
        window_seconds=60,
        authenticator=broken_authenticator,
    )
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b""}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/sessions",
        "client": ("10.0.0.7", 5000),
        "headers": [(b"x-asgp-key", USER.encode())],
    }
    anyio.run(middleware, scope, receive, send)

    assert calls == []
    assert sent[0]["status"] == 429


def _proxied_app(tmp_path: Path, trusted_hosts: str):
    """The app as uvicorn serves it with --proxy-headers --forwarded-allow-ips=<trusted_hosts>."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    app = create_app(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'rl_proxy.db').as_posix()}",
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        rate_limit_enabled=True,
        rate_limit_verify_requests=50,
        rate_limit_auth_requests=2,
        rate_limit_window_seconds=60,
        rate_limiter=RateLimiter(clock=FakeClock()),
    )
    return ProxyHeadersMiddleware(app, trusted_hosts=trusted_hosts)


def _fail_auth_from(client, forwarded_for: str) -> int:
    return client.get(
        "/api/v1/sessions",
        headers={"X-ASGP-Key": "wrong-key-0123456789", "X-Forwarded-For": forwarded_for},
    ).status_code


def test_trusted_proxy_headers_give_each_client_its_own_auth_limit(tmp_path: Path) -> None:
    # TestClient connects from the address "testclient"; trust it as the proxy.
    with _test_client(_proxied_app(tmp_path, trusted_hosts="testclient")) as client:
        assert _fail_auth_from(client, "203.0.113.5") == 401
        assert _fail_auth_from(client, "203.0.113.5") == 401
        assert _fail_auth_from(client, "203.0.113.5") == 429  # that client is locked out
        assert _fail_auth_from(client, "203.0.113.9") == 401  # a different client is not


def test_untrusted_forwarded_for_is_ignored(tmp_path: Path) -> None:
    # The connecting peer is not a trusted proxy, so a spoofed X-Forwarded-For changes nothing:
    # all requests count against the peer address.
    with _test_client(_proxied_app(tmp_path, trusted_hosts="127.0.0.1")) as client:
        assert _fail_auth_from(client, "203.0.113.5") == 401
        assert _fail_auth_from(client, "198.51.100.1") == 401
        assert _fail_auth_from(client, "192.0.2.77") == 429
