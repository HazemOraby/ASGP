import json
import logging
import time
from io import StringIO
from pathlib import Path
from uuid import UUID

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.models import AuditRecord
from app.main import create_app
from fastapi.testclient import TestClient
from sqlalchemy import select

ADMIN_KEY = "admin-test-key-000001"
USER_KEY = "user-test-key-0000002"
AGENT_KEY = "agent-test-key-000003"
KEYS = f"admin:ops:{ADMIN_KEY},user:alice:{USER_KEY},agent:runner:{AGENT_KEY}"


def _headers(key: str, *, request_id: str | None = None) -> dict[str, str]:
    headers = {"X-ASGP-Key": key}
    if request_id is not None:
        headers["X-Request-ID"] = request_id
    return headers


def test_settings_reads_log_format_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("ASGP_LOG_FORMAT", "json")
    get_settings.cache_clear()
    try:
        assert get_settings().log_format == "json"
    finally:
        get_settings.cache_clear()


def test_json_logs_include_fields_and_never_leak_secrets(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ASGP_LOG_FORMAT", "json")
    get_settings.cache_clear()
    db_url = f"sqlite+pysqlite:///{(tmp_path / 'logs.db').as_posix()}"
    app = create_app(
        database_url=db_url,
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
    )

    stream = StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_level = root.level
    root.handlers = [handler]
    try:
        configure_logging("INFO", log_format="json")
        with TestClient(app) as client:
            reg_resp = client.post(
                "/api/v1/tools/register",
                json={"name": "send_email", "sensitivity": "low"},
                headers=_headers(ADMIN_KEY, request_id="req-setup-1"),
            )
            assert reg_resp.status_code in {200, 201}
            session_id = client.post(
                "/api/v1/sessions",
                json={"intent": "Send a status update", "allowed_tools": ["send_email"]},
                headers=_headers(USER_KEY, request_id="req-session-1"),
            ).json()["session_id"]

            token_resp = client.post(
                f"/api/v1/intents/sessions/{session_id}/token",
                headers=_headers(USER_KEY, request_id="req-token-1"),
            )
            intent_token = token_resp.json().get("token") if token_resp.status_code == 200 else None

            secret_arg = "SECRET_TOOL_ARG_VALUE_XYZ"
            scanned_secret = "CONFIDENTIAL_SCANNED_PAYLOAD_ABC"

            verify_resp = client.post(
                "/api/v1/actions/verify",
                json={
                    "session_id": session_id,
                    "tool_name": "send_email",
                    "parameters": {"body": secret_arg, "api_key": "nested-secret-999"},
                    **({"intent_token": intent_token} if intent_token else {}),
                },
                headers=_headers(AGENT_KEY, request_id="req-verify-42"),
            )
            assert verify_resp.status_code == 200
            assert verify_resp.headers["X-Request-ID"] == "req-verify-42"

            ingress_resp = client.post(
                "/api/v1/content/ingress",
                json={
                    "session_id": session_id,
                    "source": "email:inbox",
                    "content": scanned_secret,
                },
                headers=_headers(AGENT_KEY, request_id="req-ingress-7"),
            )
            assert ingress_resp.status_code == 200
    finally:
        root.handlers = old_handlers
        root.setLevel(old_level)
        get_settings.cache_clear()

    raw_output = stream.getvalue()
    assert raw_output.strip()

    # None of the sensitive values may ever appear in logs.
    for forbidden in (
        ADMIN_KEY,
        USER_KEY,
        AGENT_KEY,
        secret_arg,
        "nested-secret-999",
        scanned_secret,
    ):
        assert forbidden not in raw_output
    if intent_token:
        assert intent_token not in raw_output

    parsed = [json.loads(line) for line in raw_output.splitlines() if line.strip()]
    decision_logs = [entry for entry in parsed if entry.get("request_id") == "req-verify-42"]
    assert decision_logs
    gov_logs = [entry for entry in decision_logs if entry.get("decision") is not None]
    assert gov_logs
    record = gov_logs[0]
    assert record["timestamp"]
    assert record["level"] == "INFO"
    assert record["request_id"] == "req-verify-42"
    assert record["session_id"] == session_id
    assert record["decision"] in {"ALLOW", "BLOCK", "ESCALATE"}
    assert record["deciding_layer"]


def test_every_response_carries_x_request_id(tmp_path: Path) -> None:
    db_url = f"sqlite+pysqlite:///{(tmp_path / 'reqid.db').as_posix()}"
    app = create_app(
        database_url=db_url,
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        rate_limit_enabled=True,
        rate_limit_auth_requests=1,
        rate_limit_window_seconds=60,
    )
    with TestClient(app) as client:
        # Generated when omitted
        health = client.get("/api/v1/health")
        assert health.status_code == 200
        generated = health.headers.get("X-Request-ID")
        assert generated
        UUID(generated)

        # Echoed when valid
        echoed = client.get("/api/v1/health", headers={"X-Request-ID": "trace-abc-123"})
        assert echoed.headers.get("X-Request-ID") == "trace-abc-123"

        # Invalid header is replaced with a generated UUID4
        sanitized = client.get("/api/v1/health", headers={"X-Request-ID": "bad\nvalue"})
        assert sanitized.headers.get("X-Request-ID") != "bad\nvalue"
        UUID(sanitized.headers["X-Request-ID"])

        # Present on 401 and 429 responses too
        unauth = client.get("/api/v1/sessions", headers={"X-Request-ID": "unauth-1"})
        assert unauth.status_code == 401
        assert unauth.headers.get("X-Request-ID") == "unauth-1"

        limited = client.get("/api/v1/sessions", headers={"X-Request-ID": "limited-2"})
        assert limited.status_code == 429
        assert limited.headers.get("X-Request-ID") == "limited-2"


def test_prometheus_metrics_endpoint_is_admin_only_and_complete(tmp_path: Path) -> None:
    db_url = f"sqlite+pysqlite:///{(tmp_path / 'metrics.db').as_posix()}"
    app = create_app(
        database_url=db_url,
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        approval_ttl_seconds=1,
        rate_limit_enabled=True,
        rate_limit_verify_requests=4,
        rate_limit_auth_requests=1,
        rate_limit_window_seconds=60,
    )
    with TestClient(app) as client:
        # Auth enforcement: 401 without key (also records 1st auth failure), 403 for user/agent
        assert client.get("/api/v1/metrics").status_code == 401
        assert client.get("/api/v1/metrics", headers=_headers(USER_KEY)).status_code == 403
        assert client.get("/api/v1/metrics", headers=_headers(AGENT_KEY)).status_code == 403
        assert client.get("/metrics", headers=_headers(USER_KEY)).status_code == 403

        # Trigger one auth rate-limit rejection (limit=1, so next unauthenticated call returns 429)
        assert client.get("/api/v1/sessions").status_code == 429

        # Register tools and create a session
        client.post(
            "/api/v1/tools/register",
            json={"name": "read_doc", "sensitivity": "low", "category": "read"},
            headers=_headers(ADMIN_KEY),
        )
        client.post(
            "/api/v1/tools/register",
            json={"name": "delete_db", "sensitivity": "high", "category": "delete"},
            headers=_headers(ADMIN_KEY),
        )
        session_id = client.post(
            "/api/v1/sessions",
            json={
                "intent": "Read docs and delete temporary records",
                "allowed_tools": ["read_doc", "delete_db"],
            },
            headers=_headers(USER_KEY),
        ).json()["session_id"]

        # ALLOW (verify call 1)
        r_allow = client.post(
            "/api/v1/actions/verify",
            json={"session_id": session_id, "tool_name": "read_doc", "parameters": {}},
            headers=_headers(AGENT_KEY),
        )
        assert r_allow.json()["outcome"] == "ALLOW"

        # ESCALATE -> becomes expired after 1.1s (verify call 2)
        r_esc1 = client.post(
            "/api/v1/actions/verify",
            json={"session_id": session_id, "tool_name": "delete_db", "parameters": {}},
            headers=_headers(AGENT_KEY),
        )
        assert r_esc1.json()["outcome"] == "ESCALATE"
        time.sleep(1.1)

        # Second ESCALATE -> currently pending (verify call 3)
        r_esc2 = client.post(
            "/api/v1/actions/verify",
            json={"session_id": session_id, "tool_name": "delete_db", "parameters": {}},
            headers=_headers(AGENT_KEY),
        )
        assert r_esc2.json()["outcome"] == "ESCALATE"

        # BLOCK (unregistered tool, verify call 4)
        r_block = client.post(
            "/api/v1/actions/verify",
            json={"session_id": session_id, "tool_name": "unknown_tool", "parameters": {}},
            headers=_headers(AGENT_KEY),
        )
        assert r_block.json()["outcome"] == "BLOCK"

        # 5th verify call hits rate_limit_verify_requests=4 -> 429
        r_limited = client.post(
            "/api/v1/actions/verify",
            json={"session_id": session_id, "tool_name": "read_doc", "parameters": {}},
            headers=_headers(AGENT_KEY),
        )
        assert r_limited.status_code == 429

        # Tamper audit log and run verification to trigger audit-check failure
        with app.state.services.database.session() as db:
            event = db.scalar(
                select(AuditRecord).where(
                    AuditRecord.session_id == session_id, AuditRecord.sequence == 1
                )
            )
            assert event is not None
            event.safe_parameters = {"tampered": True}
            db.commit()
        verify_audit = client.post(
            f"/api/v1/audit/{session_id}/verify",
            headers=_headers(USER_KEY),
        )
        assert verify_audit.status_code == 200
        assert verify_audit.json()["valid"] is False

        metrics_resp = client.get("/api/v1/metrics", headers=_headers(ADMIN_KEY))
        assert metrics_resp.status_code == 200
        assert "text/plain" in metrics_resp.headers["content-type"]
        body = metrics_resp.text

        assert 'asgp_decisions_total{outcome="allow"} 1' in body
        assert 'asgp_decisions_total{outcome="block"} 1' in body
        assert 'asgp_decisions_total{outcome="escalate"} 2' in body
        assert "asgp_pipeline_latency_seconds_count 4" in body
        assert 'asgp_pipeline_latency_seconds_bucket{le="+Inf"} 4' in body
        assert "asgp_approvals_pending 1" in body
        assert "asgp_approvals_expired 1" in body
        assert 'asgp_rate_limit_rejections_total{bucket="auth_fail"} 1' in body
        assert 'asgp_rate_limit_rejections_total{bucket="verify"} 1' in body
        assert "asgp_audit_check_failures_total 1" in body

        # Root /metrics serves the same Prometheus payload
        root_metrics = client.get("/metrics", headers=_headers(ADMIN_KEY))
        assert root_metrics.status_code == 200
        assert "asgp_decisions_total" in root_metrics.text


def test_redis_limiter_counts_its_429_answers() -> None:
    """The Redis backend answers 429 and counts it like the in-memory one (no crash)."""
    import anyio
    from app.core.ratelimit import RateLimitDecision, RateLimitMiddleware, RedisRateLimiter

    class FullRedis(RedisRateLimiter):
        def __init__(self) -> None:  # no Redis server: every window is already full
            self._init_rejections()

        def _evaluate(self, bucket, subject, *, limit, window_seconds, action):
            return RateLimitDecision(False, limit, 0, 30)

    limiter = FullRedis()

    async def app(scope, receive, send):
        raise AssertionError("a rate-limited request must not reach the app")

    middleware = RateLimitMiddleware(
        app,
        limiter=limiter,
        api_prefix="/api/v1",
        verify_limit=2,
        auth_limit=2,
        window_seconds=60,
        authenticator=lambda key: True,
    )
    messages: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/actions/verify",
        "headers": [(b"x-asgp-key", b"agent-key")],
        "client": ("10.0.0.1", 1234),
    }
    anyio.run(middleware, scope, receive, send)
    assert messages[0]["status"] == 429
    assert limiter.rejection_counts()["verify"] + limiter.rejection_counts()["auth_fail"] == 1


def test_operational_metric_counters_are_shared_and_survive_restart(tmp_path: Path) -> None:
    """Independent workers and a recreated store see the same durable counters."""
    from concurrent.futures import ThreadPoolExecutor

    from app.core.ratelimit import RateLimiter
    from app.db.session import Database
    from app.services.notify import ApprovalNotifier
    from app.services.store import DatabaseStore
    from httpx import MockTransport, Response

    db_url = f"sqlite+pysqlite:///{(tmp_path / 'persistent-metrics.db').as_posix()}"
    first_database = Database(db_url)
    first_database.create_schema()
    first_store = DatabaseStore(first_database)
    second_store = DatabaseStore(Database(db_url))
    first_worker = RateLimiter(counter_store=first_store)
    second_worker = RateLimiter(counter_store=second_store)

    first_worker.record_rejection("verify")
    second_worker.record_rejection("verify")
    second_worker.record_rejection("auth_fail")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(
            pool.map(
                lambda worker: [worker.record_rejection("verify") for _ in range(10)],
                [first_worker, second_worker] * 2,
            )
        )
    first_store.record_audit_check_failure()
    notifier = ApprovalNotifier(
        "https://approver.example.test/webhook",
        "test-secret",
        transport=MockTransport(lambda _: Response(204)),
        counter_store=first_store,
    )
    notifier._count("sent")
    first_store.flush_metric_counters()
    second_store.flush_metric_counters()

    assert first_worker.rejection_counts() == {"verify": 42, "auth_fail": 1}
    assert second_worker.rejection_counts() == {"verify": 42, "auth_fail": 1}
    assert second_store.audit_check_failures() == 1
    assert notifier.counts() == {"sent": 1, "failed": 0, "dropped": 0}

    # A fresh process/store, like a restart, starts with no local state but reads durable totals.
    restarted_store = DatabaseStore(Database(db_url))
    restarted_worker = RateLimiter(counter_store=restarted_store)
    assert restarted_worker.rejection_counts() == {"verify": 42, "auth_fail": 1}
    assert restarted_store.audit_check_failures() == 1
    assert restarted_store.prometheus_metrics_snapshot()["audit_check_failures"] == 1
    restarted_notifier = ApprovalNotifier(
        "https://approver.example.test/webhook",
        "test-secret",
        transport=MockTransport(lambda _: Response(204)),
        counter_store=restarted_store,
    )
    assert restarted_notifier.counts() == {"sent": 1, "failed": 0, "dropped": 0}

    notifier.close()
    restarted_notifier.close()
    first_store.close()
    second_store.close()
    restarted_store.close()
    first_database.engine.dispose()


def test_redis_operational_counters_are_shared_between_app_instances(
    tmp_path: Path, monkeypatch
) -> None:
    """Apps configured for Redis read rate-limit and audit totals from shared Redis state."""
    import threading

    import app.main as main_module
    from app.services.metric_counters import RedisMetricCounterStore

    class SharedRedisState:
        def __init__(self) -> None:
            self.values: dict[str, int] = {}
            self.lock = threading.Lock()

    class RedisClient:
        def __init__(self, state: SharedRedisState) -> None:
            self.state = state

        def incrby(self, key: str, amount: int) -> int:
            with self.state.lock:
                self.state.values[key] = self.state.values.get(key, 0) + amount
                return self.state.values[key]

        def mget(self, keys: list[str]) -> list[int | None]:
            with self.state.lock:
                return [self.state.values.get(key) for key in keys]

    settings = get_settings().model_copy(
        update={"environment": "test", "rate_limit_backend": "redis", "rate_limit_enabled": False}
    )
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    redis_state = SharedRedisState()
    monkeypatch.setattr(
        main_module,
        "RedisMetricCounterStore",
        lambda url: RedisMetricCounterStore(url, client=RedisClient(redis_state)),
    )

    first_app = create_app(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'redis-worker-one.db').as_posix()}",
        initialize_schema=True,
        auth_mode="disabled",
    )
    second_app = create_app(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'redis-worker-two.db').as_posix()}",
        initialize_schema=True,
        auth_mode="disabled",
    )

    first_app.state.rate_limiter.record_rejection("verify")
    second_app.state.rate_limiter.record_rejection("verify")
    second_app.state.services.store.record_audit_check_failure()
    first_app.state.services.store.flush_metric_counters()
    second_app.state.services.store.flush_metric_counters()

    assert first_app.state.rate_limiter.rejection_counts() == {"verify": 2, "auth_fail": 0}
    assert second_app.state.rate_limiter.rejection_counts() == {"verify": 2, "auth_fail": 0}
    assert first_app.state.services.store.audit_check_failures() == 1
    assert second_app.state.services.store.audit_check_failures() == 1
    assert first_app.state.services.store.prometheus_metrics_snapshot()["audit_check_failures"] == 1

    restarted_app = create_app(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'redis-worker-restarted.db').as_posix()}",
        initialize_schema=True,
        auth_mode="disabled",
    )
    assert restarted_app.state.rate_limiter.rejection_counts() == {"verify": 2, "auth_fail": 0}
    assert restarted_app.state.services.store.audit_check_failures() == 1

    for app in (first_app, second_app, restarted_app):
        app.state.services.store.close()


def test_actual_redis_counters_are_shared_between_app_instances(
    tmp_path: Path, monkeypatch
) -> None:
    """The CI Redis service backs counters from independent configured app instances."""
    import os

    import app.main as main_module
    import pytest

    redis_url = os.getenv("ASGP_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("requires the CI Redis service (ASGP_TEST_REDIS_URL)")

    settings = get_settings().model_copy(
        update={
            "environment": "test",
            "rate_limit_backend": "redis",
            "rate_limit_redis_url": redis_url,
            "rate_limit_enabled": False,
        }
    )
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)

    apps = [
        create_app(
            database_url=f"sqlite+pysqlite:///{(tmp_path / f'redis-app-{index}.db').as_posix()}",
            initialize_schema=True,
            auth_mode="disabled",
        )
        for index in range(2)
    ]
    initial_rejections = apps[0].state.rate_limiter.rejection_counts()
    initial_audit_failures = apps[0].state.services.store.audit_check_failures()

    apps[0].state.rate_limiter.record_rejection("verify")
    apps[1].state.rate_limiter.record_rejection("verify")
    apps[1].state.services.store.record_audit_check_failure()
    for app in apps:
        app.state.services.store.flush_metric_counters()

    for app in apps:
        assert app.state.rate_limiter.rejection_counts()["verify"] == (
            initial_rejections["verify"] + 2
        )
        assert app.state.services.store.audit_check_failures() == initial_audit_failures + 1

    for app in apps:
        app.state.services.store.close()
