"""ASGP-80: document the shared storage for operational counters."""

from collections import Counter
from pathlib import Path
from threading import Event, Lock

ROOT = Path(__file__).resolve().parents[2]
DEPLOYMENT = (ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
LIMITATIONS = (ROOT / "docs" / "LIMITATIONS.md").read_text(encoding="utf-8")


def test_metrics_document_shared_redis_and_database_counter_backends() -> None:
    assert "ASGP_RATE_LIMIT_BACKEND=redis" in DEPLOYMENT
    assert "atomic database counters" in DEPLOYMENT
    assert "flushed values are shared across workers" in DEPLOYMENT
    assert "ASGP_RATE_LIMIT_BACKEND=redis" in LIMITATIONS
    assert "Redis persistence must be enabled" in DEPLOYMENT
    assert "Forced termination can lose" in LIMITATIONS


def test_counter_buffer_coalesces_rejections_per_flush_and_flushes_on_close() -> None:
    from app.services.metric_counters import BufferedMetricCounterStore

    class CountingStore:
        def __init__(self) -> None:
            self.values: Counter[str] = Counter()
            self.writes: list[tuple[str, int]] = []

        def increment_metric_counter(self, name: str, amount: int = 1) -> None:
            self.writes.append((name, amount))
            self.values[name] += amount

        def metric_counter_values(self, prefix: str) -> dict[str, int]:
            return {name: value for name, value in self.values.items() if name.startswith(prefix)}

    persistent = CountingStore()
    buffer = BufferedMetricCounterStore(persistent, flush_interval_seconds=60)
    name = "rate_limit_rejections:verify"
    for _ in range(1000):
        buffer.increment_metric_counter(name)

    assert persistent.writes == []
    assert buffer.metric_counter_values("rate_limit_rejections:") == {name: 1000}
    assert buffer.flush()
    assert persistent.writes == [(name, 1000)]

    for _ in range(7):
        buffer.increment_metric_counter(name)
    assert buffer.close()
    assert persistent.writes == [(name, 1000), (name, 7)]


def test_metric_flush_worker_batches_deltas_periodically() -> None:
    from app.services.metric_counters import BufferedMetricCounterStore

    flushed = Event()

    class SignalingStore:
        def __init__(self) -> None:
            self.calls: list[tuple[str, int]] = []
            self.lock = Lock()

        def increment_metric_counter(self, name: str, amount: int = 1) -> None:
            with self.lock:
                self.calls.append((name, amount))
            flushed.set()

        def metric_counter_values(self, prefix: str) -> dict[str, int]:
            return {}

    persistent = SignalingStore()
    buffer = BufferedMetricCounterStore(persistent, flush_interval_seconds=0.5)
    for _ in range(250):
        buffer.increment_metric_counter("audit_check_failures")

    assert flushed.wait(timeout=3)
    assert persistent.calls == [("audit_check_failures", 250)]
    assert buffer.close()


def test_failed_metric_flush_does_not_break_429_or_log_tracebacks(caplog) -> None:
    import anyio
    from app.core.ratelimit import (
        RateLimitDecision,
        RateLimiter,
        RateLimitMiddleware,
    )
    from app.services.metric_counters import BufferedMetricCounterStore

    class BrokenStore:
        def __init__(self) -> None:
            self.writes: list[tuple[str, int]] = []

        def increment_metric_counter(self, name: str, amount: int = 1) -> None:
            self.writes.append((name, amount))
            raise OSError("store offline")

        def metric_counter_values(self, prefix: str) -> dict[str, int]:
            raise OSError("store offline")

    class RejectingLimiter(RateLimiter):
        def peek(self, bucket, subject, *, limit, window_seconds):
            return RateLimitDecision(bucket == "auth_fail", limit, 0, 10)

        def consume(self, bucket, subject, *, limit, window_seconds):
            return RateLimitDecision(False, limit, 0, 10)

    persistent = BrokenStore()
    buffer = BufferedMetricCounterStore(persistent, flush_interval_seconds=60)
    limiter = RejectingLimiter(counter_store=buffer)

    async def app(scope, receive, send):
        raise AssertionError("a rejected request must not reach the app")

    messages: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        messages.append(message)

    middleware = RateLimitMiddleware(
        app,
        limiter=limiter,
        api_prefix="/api/v1",
        verify_limit=1,
        auth_limit=1,
        window_seconds=60,
        authenticator=lambda _: True,
    )
    anyio.run(
        middleware,
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/actions/verify",
            "headers": [(b"x-asgp-key", b"valid-agent-key")],
            "client": ("192.0.2.10", 1234),
        },
        receive,
        send,
    )

    assert messages[0]["status"] == 429
    assert persistent.writes == []
    assert not buffer.flush()
    assert not buffer.flush()
    assert persistent.writes == [("rate_limit_rejections:verify", 1)] * 2
    warnings = [
        record
        for record in caplog.records
        if "Shared metric counter flush failed" in record.message
    ]
    assert len(warnings) == 1
    assert warnings[0].exc_info is None
    assert buffer.close() is False
